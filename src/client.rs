use crate::*;
use reqwest::header::HeaderValue;
use std::{
    path::PathBuf,
    sync::{Arc, atomic::AtomicBool},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::{
    sync::{Mutex, OnceCell},
    time::Instant,
};

#[derive(Clone)]
pub struct Client(pub(crate) Arc<Inner>);
pub(crate) struct Inner {
    pub http: reqwest::Client,
    pub endpoint: String,
    pub cookies: crate::session::Cookies,
    pub identity: OnceCell<String>,
    pub store: OnceCell<crate::storage::Store>,
    pub writes: Mutex<()>,
    pub next: Mutex<Instant>,
    pub listening: AtomicBool,
    pub config: ClientBuilder,
}
enum Auth {
    Email,
    File(PathBuf),
    Raw(String),
}
pub struct ClientBuilder {
    auth: Option<Auth>,
    endpoint: String,
    proxy: Option<String>,
    pub(crate) timeout: Duration,
    pub(crate) attempts: u32,
    pub(crate) spacing: Duration,
    pub(crate) storage: Storage,
    pub(crate) mark: bool,
    pub(crate) reviews: bool,
    pub(crate) interval: Duration,
    pub(crate) limit: usize,
    pub(crate) capacity: usize,
    pub(crate) ws: bool,
    track_session_updates: bool,
}
impl Default for ClientBuilder {
    fn default() -> Self {
        Self {
            auth: None,
            endpoint: "https://playerok.com/graphql".into(),
            proxy: None,
            timeout: Duration::from_secs(30),
            attempts: 3,
            spacing: Duration::from_millis(100),
            storage: Storage::Memory,
            mark: false,
            reviews: false,
            interval: Duration::from_secs(25),
            limit: 5000,
            capacity: 256,
            ws: true,
            track_session_updates: false,
        }
    }
}
macro_rules! setting {
    ($name:ident,$field:ident,$ty:ty) => {
        pub fn $name(mut self, v: $ty) -> Self {
            self.$field = v;
            self
        }
    };
}
impl ClientBuilder {
    pub fn cookies_file(mut self, p: impl Into<PathBuf>) -> Self {
        self.auth = Some(Auth::File(p.into()));
        self
    }
    pub fn cookies(mut self, v: impl Into<String>) -> Self {
        self.auth = Some(Auth::Raw(v.into()));
        self
    }
    pub fn token(self, v: &str) -> Self {
        self.cookies(format!("token={v}"))
    }
    pub fn proxy(mut self, v: impl Into<String>) -> Self {
        self.proxy = Some(v.into());
        self
    }
    /// Use a loopback GraphQL endpoint for local development.
    pub fn local_endpoint(mut self, addr: std::net::SocketAddr) -> Self {
        self.endpoint = format!("http://{addr}/graphql");
        self
    }
    setting!(timeout, timeout, Duration);
    setting!(attempts, attempts, u32);
    setting!(request_spacing, spacing, Duration);
    setting!(storage, storage, Storage);
    setting!(include_reviews, reviews, bool);
    setting!(mark_read_on_start, mark, bool);
    setting!(poll_interval, interval, Duration);
    setting!(snapshot_limit, limit, usize);
    setting!(capacity, capacity, usize);
    setting!(websocket, ws, bool);
    /// Opt in to collecting token and refresh updates for explicit account verification.
    pub fn track_session_updates(mut self, enabled: bool) -> Self {
        self.track_session_updates = enabled;
        self
    }
    pub(crate) async fn email_client(mut self) -> Result<Client> {
        if self.auth.is_some() {
            return Err(Error::Invalid("choose either cookies or email login"));
        }
        self.auth = Some(Auth::Email);
        self.build().await
    }
    pub async fn build(mut self) -> Result<Client> {
        if self.timeout.is_zero()
            || self.interval.is_zero()
            || self.limit == 0
            || self.limit == usize::MAX
            || self.capacity < 2
            || self.attempts == 0
        {
            return Err(Error::Invalid("configuration"));
        }
        if self.endpoint.starts_with("http:")
            && !self.endpoint[7..]
                .trim_end_matches("/graphql")
                .parse::<std::net::SocketAddr>()
                .is_ok_and(|a| a.ip().is_loopback())
        {
            return Err(Error::Invalid("endpoint"));
        }
        let cookies = match self.auth.take().ok_or(Error::Authentication)? {
            Auth::Email => HeaderValue::from_static(""),
            Auth::File(p) => file(p).await?,
            Auth::Raw(s) => header(&s)?,
        };
        let mut http = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .user_agent(concat!("playerok-sdk/", env!("CARGO_PKG_VERSION")))
            .no_proxy();
        if let Some(p) = self.proxy.take() {
            http = http.proxy(reqwest::Proxy::all(p).map_err(|_| Error::Invalid("proxy"))?);
            self.ws = false;
        }
        Ok(Client(Arc::new(Inner {
            http: http.build().map_err(|_| Error::Transport)?,
            endpoint: self.endpoint.clone(),
            cookies: crate::session::Cookies::new(cookies, self.track_session_updates),
            identity: OnceCell::new(),
            store: OnceCell::new(),
            writes: Mutex::new(()),
            next: Mutex::new(Instant::now()),
            listening: AtomicBool::new(false),
            config: self,
        })))
    }
}
fn header(s: &str) -> Result<HeaderValue> {
    if !s.split(';').any(|v| {
        v.trim()
            .split_once('=')
            .is_some_and(|(k, v)| !k.is_empty() && !v.is_empty())
    }) {
        return Err(Error::Authentication);
    }
    let mut h = HeaderValue::from_str(s).map_err(|_| Error::Authentication)?;
    h.set_sensitive(true);
    Ok(h)
}
async fn file(p: PathBuf) -> Result<HeaderValue> {
    let data = tokio::fs::read_to_string(p)
        .await
        .map_err(|_| Error::Authentication)?;
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    let mut pairs = Vec::new();
    for line in data.lines() {
        let line = line.strip_prefix("#HttpOnly_").unwrap_or(line);
        if line.starts_with('#') {
            continue;
        }
        let fields: Vec<_> = line.split('\t').collect();
        if let [domain, _, path, _, expires, key, val] = fields.as_slice()
            && domain.trim_start_matches('.') == "playerok.com"
            && matches!(*path, "/" | "/graphql")
            && expires.parse::<u64>().is_ok_and(|t| t == 0 || t > now)
            && !val.is_empty()
        {
            pairs.push(format!("{key}={val}"))
        }
    }
    header(&pairs.join("; "))
}
impl Client {
    pub fn builder() -> ClientBuilder {
        ClientBuilder::default()
    }
    pub async fn account_id(&self) -> Result<&str> {
        self.0
            .identity
            .get_or_try_init(|| async { Ok(self.profile().get().await?.id) })
            .await
            .map(String::as_str)
    }
    pub(crate) fn replace(&mut self, cookies: HeaderValue) -> Result<()> {
        let state = Arc::get_mut(&mut self.0).ok_or(Error::Invalid(
            "drop clones and event streams before updating credentials",
        ))?;
        state.cookies = crate::session::Cookies::new(cookies, state.config.track_session_updates);
        state.identity.take();
        state.store.take();
        Ok(())
    }
    pub fn update_credentials(&mut self, cookies: &str) -> Result<()> {
        self.replace(header(cookies)?)
    }
    pub async fn reload_cookies(&mut self, path: impl Into<PathBuf>) -> Result<()> {
        self.replace(file(path.into()).await?)
    }
}

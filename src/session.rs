//! Optional, account-checked rotation of Playerok session cookies.
//! No file access here. Only the owner of the bot's private cookie file persists changes.
use crate::*;
use reqwest::header::{HeaderMap, HeaderValue, SET_COOKIE};
use serde::Serialize;
use std::{
    sync::Mutex,
    time::{SystemTime, UNIX_EPOCH},
};
use tokio::sync::{Mutex as AsyncMutex, MutexGuard, Notify};

/// An authenticated change to the session. Treat serialized values as secrets.
/// Each changed field is (value, Unix expiry), with zero denoting a session cookie.
/// An empty refresh value revokes that cookie. A revoked token stops the session.
#[derive(Default, Clone, Serialize)]
pub struct SessionChange {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub token: Option<(String, u64)>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refresh: Option<(String, u64)>,
}

struct State {
    header: HeaderValue,
    pending: SessionChange,
    confirmed: SessionChange,
}

pub(crate) struct Cookies {
    state: Mutex<State>,
    changed: Notify,
    pub(crate) track: bool,
    gate: AsyncMutex<()>,
}

fn unix_time(t: SystemTime) -> u64 {
    t.duration_since(UNIX_EPOCH).unwrap_or_default().as_secs()
}

fn parse(line: &str, now: u64) -> Option<(&str, String, u64)> {
    let mut parts = line.split(';').map(str::trim);
    let (key, value) = parts.next()?.split_once('=')?;
    if !matches!(key, "token" | "refresh")
        || value.len() > 16384
        || value
            .bytes()
            .any(|b| !b.is_ascii_graphic() || matches!(b, b',' | b'"' | b'\\'))
    {
        return None;
    }
    let mut expiry = None;
    let mut age = None;
    for attr in parts {
        let Some((name, v)) = attr.split_once('=') else {
            continue;
        };
        match name.trim().to_ascii_lowercase().as_str() {
            "domain"
                if !v
                    .strip_prefix('.')
                    .unwrap_or(v)
                    .eq_ignore_ascii_case("playerok.com") =>
            {
                return None;
            }
            "path" if !matches!(v, "/" | "/graphql") => return None,
            "max-age" => age = Some(v.parse::<i64>().ok()?),
            "expires" => expiry = Some(httpdate::parse_http_date(v).ok().map(unix_time)),
            _ => {}
        }
    }
    let expires = match age {
        Some(seconds) => now.checked_add(seconds.max(0) as u64)?,
        None => expiry.unwrap_or(Some(0))?,
    };
    if expires > 253402300799 {
        return None;
    }
    if value.is_empty() || ((age.is_some() || expiry.is_some()) && expires <= now) {
        return Some((key, String::new(), 0));
    }
    Some((key, value.to_owned(), expires))
}

impl Cookies {
    pub fn new(header: HeaderValue, track: bool) -> Self {
        Self {
            state: Mutex::new(State {
                header,
                pending: SessionChange::default(),
                confirmed: SessionChange::default(),
            }),
            changed: Notify::new(),
            gate: AsyncMutex::new(()),
            track,
        }
    }

    pub fn header(&self) -> HeaderValue {
        self.state.lock().unwrap().header.clone()
    }

    pub fn observe(&self, headers: &HeaderMap) {
        if self.track && self.state.lock().unwrap().pending.observe(headers) {
            self.changed.notify_one();
        }
    }

    // Only the retry of the same read (e.g. APQ fallback) can use a candidate
    // directly. New operations must pass the account check under the gate.
    pub fn retry_header(&self) -> Result<HeaderValue> {
        let state = self.state.lock().unwrap();
        state.pending.apply(&state.header)
    }
}

impl SessionChange {
    fn empty(&self) -> bool {
        self.token.is_none() && self.refresh.is_none()
    }

    fn extend(&mut self, newer: Self) {
        if newer.token.is_some() {
            self.token = newer.token;
        }
        if newer.refresh.is_some() {
            self.refresh = newer.refresh;
        }
    }

    pub(crate) fn observe(&mut self, headers: &HeaderMap) -> bool {
        let mut changed = false;
        let now = unix_time(SystemTime::now());
        for line in headers.get_all(SET_COOKIE) {
            if let Some((key, value, expires)) = line.to_str().ok().and_then(|s| parse(s, now)) {
                let field = if key == "token" {
                    &mut self.token
                } else {
                    &mut self.refresh
                };
                *field = Some((value, expires));
                changed = true;
            }
        }
        changed
    }

    pub(crate) fn apply(&self, old: &HeaderValue) -> Result<HeaderValue> {
        if self.empty() {
            return Ok(old.clone());
        }
        if self.token.as_ref().is_some_and(|(v, _)| v.is_empty()) {
            return Err(Error::Authentication);
        }
        let mut pairs = Vec::new();
        for part in old
            .to_str()
            .map_err(|_| Error::Authentication)?
            .split(';')
            .map(str::trim)
        {
            if let Some((key, _)) = part.split_once('=')
                && !(key == "token" && self.token.is_some()
                    || key == "refresh" && self.refresh.is_some())
            {
                pairs.push(part.to_string());
            }
        }
        for (key, change) in [("token", &self.token), ("refresh", &self.refresh)] {
            if let Some((value, _)) = change
                && !value.is_empty()
            {
                pairs.push(format!("{key}={value}"));
            }
        }
        let mut header =
            HeaderValue::from_str(&pairs.join("; ")).map_err(|_| Error::Authentication)?;
        header.set_sensitive(true);
        Ok(header)
    }
}

impl Client {
    /// Wait for a possible change. Use a single consumer and enable tracking on the builder.
    pub async fn session_changed(&self) {
        self.0.cookies.changed.notified().await;
    }

    // Serialize only opted-in clients. Held across the whole HTTP exchange or WS
    // handshake, never for the lifetime of a subscription.
    pub(crate) async fn session_request(&self) -> Result<Option<MutexGuard<'_, ()>>> {
        let cookies = &self.0.cookies;
        if !cookies.track {
            return Ok(None);
        }
        let guard = cookies.gate.lock().await;
        if let Some(account) = self.0.identity.get() {
            self.verify_pending(account).await?;
        }
        Ok(Some(guard))
    }

    // Caller holds gate. Leave the pending pair intact on cancellation or a
    // temporary network failure. A successful viewer may itself rotate both cookies.
    async fn verify_pending(&self, account: &str) -> Result<()> {
        let cookies = &self.0.cookies;
        let (old, mut delta) = {
            let state = cookies.state.lock().unwrap();
            if state.pending.empty() {
                return Ok(());
            }
            (state.header.clone(), state.pending.clone())
        };
        if delta.apply(&old)? != old {
            let viewer: Option<Profile> = self
                .execute(
                    "viewer",
                    serde_json::json!({}),
                    vec![],
                    None,
                    Some(&mut delta),
                )
                .await?;
            if !viewer.is_some_and(|u| u.id == account) {
                cookies.state.lock().unwrap().pending = SessionChange::default();
                return Err(Error::Authentication);
            }
        }
        let mut state = cookies.state.lock().unwrap();
        state.header = delta.apply(&old)?;
        state.confirmed.extend(delta);
        state.pending = SessionChange::default();
        Ok(())
    }

    /// Check new credentials against the signed-in viewer and take all updates
    /// since the previous save. Never expose the returned values to users or logs.
    pub async fn accept_session_change(&self, account: &str) -> Result<Option<SessionChange>> {
        let cookies = &self.0.cookies;
        let _guard = cookies.gate.lock().await;
        if account.is_empty() || self.0.identity.get().is_some_and(|id| id != account) {
            return Err(Error::Authentication);
        }
        self.verify_pending(account).await?;
        let mut state = cookies.state.lock().unwrap();
        Ok((!state.confirmed.empty()).then(|| std::mem::take(&mut state.confirmed)))
    }
}

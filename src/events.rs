use crate::{
    storage::Store,
    websocket::{self, Frame},
    *,
};
use futures_util::{TryStreamExt, pin_mut};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    sync::{Arc, atomic::Ordering},
    time::Duration,
};
use tokio::{
    sync::mpsc,
    task::JoinHandle,
    time::{Instant, sleep_until},
};

#[derive(Debug, Serialize, Deserialize)]
pub enum Event {
    Ready,
    Connected,
    Gap {
        chat_id: Option<String>,
    },
    ChatCreated(Chat),
    ChatUpdated(Chat),
    Message {
        chat_id: String,
        message: Message,
    },
    DealCreated(Deal),
    DealUpdated(Deal),
    DealPaid(Deal),
    DealStatusChanged(Deal),
    DealProblem(Deal),
    UserUpdated(User),
    ItemCreated(Item),
    ItemUpdated(Item),
    ReviewCreated(Review),
    ReviewUpdated(Review),
    ReviewsUnavailable,
    /// First successful snapshot, or recovery after a failed poll.
    Synchronized {
        reviews_available: bool,
    },
}
pub struct Delivery {
    pub event: Event,
    pub key: String,
    pub(crate) store: Store,
}
impl Delivery {
    pub fn account_id(&self) -> &str {
        &self.store.account
    }
    pub async fn ack(self) -> Result<()> {
        if !self.key.is_empty() && !self.store.change(&self.key, true).await? {
            return Err(Error::Storage);
        }
        Ok(())
    }
}
#[derive(Default, Serialize, Deserialize)]
pub(crate) struct Snapshot {
    initialized: bool,
    chats: HashMap<String, ChatState>,
    deals: HashMap<String, DealState>,
    #[serde(default)]
    reviews: Option<HashMap<String, String>>,
    recent: VecDeque<String>,
    versions: HashMap<String, String>,
    sequence: u64,
}
#[derive(Clone, PartialEq, Serialize, Deserialize)]
struct ChatState {
    last: Option<String>,
    unread: Option<u64>,
}
#[derive(PartialEq, Serialize, Deserialize)]
struct DealState {
    status: Option<String>,
    problem: Option<bool>,
}
struct Worker(JoinHandle<()>);
impl Drop for Worker {
    fn drop(&mut self) {
        self.0.abort()
    }
}
pub struct EventStream {
    rx: mpsc::Receiver<Result<Delivery>>,
    worker: Worker,
    client: Client,
}
impl Drop for EventStream {
    fn drop(&mut self) {
        self.worker.0.abort();
        self.client.0.listening.store(false, Ordering::Release)
    }
}
impl EventStream {
    /// Receiving a durable event claims it. Call Delivery::ack after processing.
    pub async fn next(&mut self) -> Option<Result<Delivery>> {
        loop {
            let d = match self.rx.recv().await? {
                Ok(d) => d,
                Err(e) => return Some(Err(e)),
            };
            if d.key.is_empty() {
                return Some(Ok(d));
            }
            match d.store.change(&d.key, false).await {
                Ok(true) => return Some(Ok(d)),
                Ok(false) => continue,
                Err(e) => return Some(Err(e)),
            }
        }
    }
    pub async fn close(mut self) {
        self.worker.0.abort();
        let _ = (&mut self.worker.0).await;
    }
}
impl Client {
    pub async fn claimed_events(&self) -> Result<Vec<Delivery>> {
        Ok(Store::open(self)
            .await?
            .pending(true, 0, -1)
            .await?
            .into_iter()
            .map(|(_, delivery)| delivery)
            .collect())
    }
    pub async fn events(&self) -> Result<EventStream> {
        let store = Store::open(self).await?;
        if self.0.listening.swap(true, Ordering::AcqRel) {
            return Err(Error::AlreadyListening);
        }
        let (tx, rx) = mpsc::channel(self.0.config.capacity);
        let client = self.clone();
        let worker = Worker(tokio::spawn(async move {
            let mut engine = Engine {
                client,
                store,
                tx,
                state: Arc::default(),
                recent: HashSet::new(),
                synced: false,
                reviews_failed: false,
                history: History::default(),
                broken_chats: HashSet::new(),
            };
            if let Err(e) = engine.run().await {
                let _ = engine.tx.send(Err(e)).await;
            }
        }));
        Ok(EventStream {
            rx,
            worker,
            client: self.clone(),
        })
    }
}

struct Engine {
    client: Client,
    store: Store,
    tx: mpsc::Sender<Result<Delivery>>,
    state: Arc<Snapshot>,
    recent: HashSet<String>,
    synced: bool,
    reviews_failed: bool,
    history: History,
    broken_chats: HashSet<String>,
}

// The SDK has no documented sort value for deals or testimonials. Read the
// default head through the first page overlapping the last successful snapshot,
// revisit open deals by id, and periodically reconcile the entire collection.
const FULL_INTERVAL: Duration = Duration::from_secs(6 * 3600);
const PAGE_SIZE: usize = 100;
const OPEN_BATCH: usize = 10;

#[derive(Default)]
struct History {
    deals: Option<Instant>,
    reviews: Option<Instant>,
    next_open: usize,
}

fn due(last: Option<Instant>) -> bool {
    last.is_none_or(|t| t.elapsed() >= FULL_INTERVAL)
}

async fn scan<'a, T: serde::de::DeserializeOwned + 'a>(
    list: List<'a, T>,
    full: bool,
    mut observe: impl FnMut(T) -> Result<bool>,
) -> Result<()> {
    let stream = list.first(PAGE_SIZE).stream(usize::MAX);
    pin_mut!(stream);
    let mut overlap = false;
    let mut count = 0;
    while let Some(row) = stream.try_next().await? {
        overlap |= observe(row)?;
        count += 1;
        if !full && overlap && count % PAGE_SIZE == 0 {
            break;
        }
    }
    Ok(())
}

impl Engine {
    async fn emit(&self, event: Event) -> Result<()> {
        self.tx
            .send(Ok(Delivery {
                store: self.store.clone(),
                key: String::new(),
                event,
            }))
            .await
            .map_err(|_| Error::Transport)
    }
    async fn run(&mut self) -> Result<()> {
        self.state = Arc::new(self.store.load().await?);
        self.recent.extend(self.state.recent.iter().cloned());
        // Replay in bounded batches before polling. A slow consumer cannot load
        // the complete durable queue into memory.
        let mut cursor = 0;
        loop {
            let rows = self
                .store
                .pending(false, cursor, self.client.0.config.capacity.min(256) as i64)
                .await?;
            if rows.is_empty() {
                break;
            }
            for (rowid, delivery) in rows {
                self.tx
                    .send(Ok(delivery))
                    .await
                    .map_err(|_| Error::Transport)?;
                cursor = rowid;
            }
        }
        let cfg = &self.client.0.config;
        let (sender, mut frames) = mpsc::channel(cfg.capacity);
        let _ws = cfg.ws.then(|| {
            Worker(tokio::spawn(websocket::run(
                self.client.clone(),
                self.store.account.to_string(),
                sender,
            )))
        });
        let mut ready = false;
        let mut push = false;
        let mut last_sync = Instant::now();
        let mut next = Instant::now();
        loop {
            let frame = tokio::select! {
                biased;
                _ = sleep_until(next) => None,
                f = frames.recv(), if self.client.0.config.ws && ready => Some(f.ok_or(Error::Transport)?)
            };
            let mut chats = !push
                || !self.broken_chats.is_empty()
                || last_sync.elapsed() >= Duration::from_secs(300);
            let scheduled = frame.is_none();
            let mut data = None;
            match frame {
                Some(Frame::Gap) => {
                    push = false;
                    chats = true;
                    self.emit(Event::Gap { chat_id: None }).await?;
                }
                Some(Frame::Connected) => {
                    self.emit(Event::Connected).await?;
                    if last_sync.elapsed() < Duration::from_secs(3) {
                        continue;
                    }
                    chats = true;
                }
                Some(Frame::Data(name, value)) => {
                    data = Some((name, value));
                }
                None => {}
            }
            let result = if let Some((name, value)) = data {
                self.push(name, value).await.map(|updated| {
                    push |= updated;
                })
            } else {
                let res = self.poll(chats).await;
                if res.is_ok() && chats {
                    last_sync = Instant::now();
                }
                res
            };
            if scheduled {
                next = Instant::now() + self.client.0.config.interval;
            }
            match result {
                Err(e @ Error::Authentication) | Err(e @ Error::Storage) => return Err(e),
                Err(e) => {
                    push = false;
                    self.synced = false;
                    self.tx.send(Err(e)).await.map_err(|_| Error::Transport)?;
                    continue;
                }
                Ok(()) => {}
            }
            if !ready {
                ready = true;
                if self.client.0.config.mark {
                    for (id, s) in &self.state.chats {
                        if s.unread.unwrap_or_default() > 0
                            && let Err(e) = self.client.chats().mark_read(id).await
                        {
                            let stop = matches!(
                                e,
                                Error::UnknownMutationResult(_) | Error::Authentication
                            );
                            self.tx.send(Err(e)).await.map_err(|_| Error::Transport)?;
                            if stop {
                                break;
                            }
                        }
                    }
                }
                self.emit(Event::Ready).await?;
            }
        }
    }
    async fn save(&mut self, events: Vec<Event>) -> Result<()> {
        let state = Arc::get_mut(&mut self.state).unwrap();
        let mut batch = Vec::with_capacity(events.len());
        for event in events {
            let once = match &event {
                Event::Message { chat_id, message } => {
                    Some(format!("message:{chat_id}:{}", message.id))
                }
                Event::DealPaid(d) => Some(format!("paid:{}", d.id)),
                Event::ChatCreated(c) => Some(format!("chat:{}", c.id)),
                Event::ItemCreated(i) => Some(format!("item:{}", i.id)),
                _ => None,
            };
            let key = if let Some(k) = once {
                if !self.recent.insert(k.clone()) {
                    continue;
                }
                state.recent.push_back(k.clone());
                while state.recent.len() > self.client.0.config.limit {
                    if let Some(expired) = state.recent.pop_front() {
                        self.recent.remove(&expired);
                    }
                }
                k
            } else {
                state.sequence += 1;
                format!("event:{}", state.sequence)
            };
            batch.push(Delivery {
                store: self.store.clone(),
                key,
                event,
            })
        }
        let batch = self.store.commit(self.state.clone(), batch).await?;
        for d in batch {
            self.tx.send(Ok(d)).await.map_err(|_| Error::Transport)?
        }
        Ok(())
    }
    async fn poll(&mut self, chats: bool) -> Result<()> {
        let mut events = vec![];
        let full = due(self.history.deals);
        let deals = self.deals(&mut events, full).await?;
        let mut current = HashMap::with_capacity(if chats { self.state.chats.len() } else { 0 });
        if chats {
            let limit = self.client.0.config.limit;
            let client = self.client.clone();
            let stream = client.chats().list().first(100).stream(limit + 1);
            pin_mut!(stream);
            let mut count = 0;
            while let Some(c) = stream.try_next().await? {
                count += 1;
                if count > limit {
                    return Err(Error::Overflow);
                }
                let key = c.id.clone();
                if let Some(state) = self.sync_chat(c, &mut events).await? {
                    current.insert(key, state);
                } else if let Some(old) = self.state.chats.get(&key) {
                    current.insert(key, old.clone());
                }
            }
        }
        let full_reviews = due(self.history.reviews);
        let reviews = if self.client.0.config.reviews {
            match self.review_snapshot(full_reviews).await {
                Ok((snapshot, changes)) => {
                    events.extend(changes);
                    Some(snapshot)
                }
                Err(e @ (Error::Authentication | Error::Storage)) => return Err(e),
                Err(_) => {
                    // A partial collection must not replace the last successful baseline.
                    events.push(Event::ReviewsUnavailable);
                    None
                }
            }
        } else {
            None
        };
        let state = Arc::get_mut(&mut self.state).unwrap();
        let reviews_available = reviews.is_some();
        if let Some(changes) = reviews {
            state
                .reviews
                .get_or_insert_with(HashMap::new)
                .extend(changes);
        }
        state.deals.extend(deals);
        if chats {
            state.chats = current
        }
        state.initialized = true;
        self.save(events).await?;
        if full {
            self.history.deals = Some(Instant::now());
        }
        if full_reviews && reviews_available {
            self.history.reviews = Some(Instant::now());
        }
        if !self.synced || (self.reviews_failed && reviews_available) {
            self.emit(Event::Synchronized { reviews_available }).await?;
        }
        self.synced = true;
        self.reviews_failed = self.client.0.config.reviews && !reviews_available;
        Ok(())
    }
    async fn review_snapshot(&self, full: bool) -> Result<(HashMap<String, String>, Vec<Event>)> {
        let mut current = HashMap::new();
        let mut changes = Vec::new();
        scan(self.client.reviews().list(), full, |review| {
            let key = review.id.clone();
            let old = self.state.reviews.as_ref().and_then(|r| r.get(&key));
            if current.contains_key(&key) {
                return Ok(old.is_some());
            }
            let mut digest = Sha256::new();
            serde_json::to_writer(&mut digest, &review).map_err(|_| Error::Protocol("review"))?;
            let version = format!("{:x}", digest.finalize());
            match old {
                None if self.state.reviews.is_some() => changes.push(Event::ReviewCreated(review)),
                Some(prior) if prior != &version => changes.push(Event::ReviewUpdated(review)),
                _ => {}
            }
            current.insert(key, version);
            Ok(old.is_some())
        })
        .await?;
        Ok((current, changes))
    }
    async fn deals(
        &mut self,
        events: &mut Vec<Event>,
        full: bool,
    ) -> Result<HashMap<String, DealState>> {
        let mut current = HashMap::new();
        scan(self.client.deals().list(), full, |d| {
            let known = self.state.deals.contains_key(&d.id);
            self.observe_deal(d, &mut current, events);
            Ok(known)
        })
        .await?;
        if !full {
            // Rotate the tail so an unusually large number of unfinished orders
            // cannot starve the next poll. Missing/forbidden details keep their baseline.
            let mut open: Vec<_> = self
                .state
                .deals
                .iter()
                .filter(|(id, d)| {
                    !current.contains_key(*id)
                        && (d.problem == Some(true)
                            || matches!(d.status.as_deref(), Some("PENDING" | "PAID" | "SENT")))
                })
                .map(|(id, _)| id)
                .collect();
            open.sort_unstable();
            let n = open.len();
            if n > 0 {
                open.rotate_left(self.history.next_open % n);
                self.history.next_open = (self.history.next_open + OPEN_BATCH.min(n)) % n;
            }
            for id in open.into_iter().take(OPEN_BATCH) {
                match self.client.deals().get(id).await {
                    Ok(Some(deal)) if deal.id == *id => {
                        self.observe_deal(deal, &mut current, events)
                    }
                    Err(e @ (Error::Authentication | Error::Storage)) => return Err(e),
                    Err(Error::RateLimited | Error::Transport) => break,
                    _ => {}
                }
            }
        }
        Ok(current)
    }

    fn observe_deal(
        &self,
        d: Deal,
        current: &mut HashMap<String, DealState>,
        events: &mut Vec<Event>,
    ) {
        if current.contains_key(&d.id) {
            return;
        }
        let old = self.state.deals.get(&d.id);
        let state = DealState {
            status: d.status.clone(),
            problem: d.has_problem,
        };
        if self.state.initialized && old != Some(&state) {
            events.push(if old.is_none() {
                Event::DealCreated(d.clone())
            } else {
                Event::DealUpdated(d.clone())
            });
            if old.and_then(|s| s.status.as_ref()) != d.status.as_ref() {
                if d.status.as_deref() == Some("PAID") {
                    events.push(Event::DealPaid(d.clone()))
                } else if old.is_some() {
                    events.push(Event::DealStatusChanged(d.clone()))
                }
            }
            if d.has_problem == Some(true) && old.and_then(|s| s.problem) != Some(true) {
                events.push(Event::DealProblem(d.clone()))
            }
        }
        current.insert(d.id, state);
    }
    async fn sync_chat(&mut self, c: Chat, out: &mut Vec<Event>) -> Result<Option<ChatState>> {
        let id = c.id.clone();
        let boundary = out.len();
        match self.chat(c, out).await {
            Ok(state) => {
                self.broken_chats.remove(&id);
                Ok(Some(state))
            }
            Err(e @ (Error::Authentication | Error::Storage)) => Err(e),
            Err(_) => {
                // ChatUpdated is staged before fetching messages. Roll it back
                // together with partial history, leaving other chats untouched.
                out.truncate(boundary);
                if self.broken_chats.insert(id.clone()) {
                    out.push(Event::Gap { chat_id: Some(id) });
                }
                Ok(None)
            }
        }
    }

    async fn chat(&self, c: Chat, out: &mut Vec<Event>) -> Result<ChatState> {
        let old = self.state.chats.get(&c.id);
        let state = ChatState {
            last: c.last_message.as_ref().map(|m| m.id.clone()),
            unread: c.unread_messages_counter,
        };
        if !self.state.initialized || old == Some(&state) {
            return Ok(state);
        }
        let boundary = old.and_then(|s| s.last.as_deref());
        let chat_id = c.id.clone();
        out.push(if old.is_none() {
            Event::ChatCreated(c)
        } else {
            Event::ChatUpdated(c)
        });
        if let Some(last) = state.last.as_deref()
            && Some(last) != boundary
        {
            let msgs = self
                .client
                .messages()
                .list(&chat_id)
                .first(100)
                .stream(self.client.0.config.limit);
            pin_mut!(msgs);
            let mut found = boundary.is_none();
            let mut batch = vec![];
            while let Some(m) = msgs.try_next().await? {
                if Some(m.id.as_str()) == boundary {
                    found = true;
                    break;
                }
                if batch.is_empty() && m.id != last {
                    continue;
                }
                batch.push(Event::Message {
                    chat_id: chat_id.clone(),
                    message: m,
                });
            }
            if batch.is_empty() {
                return Err(Error::Protocol("message head unavailable"));
            }
            if !found {
                out.push(Event::Gap {
                    chat_id: Some(chat_id),
                })
            }
            out.extend(batch.into_iter().rev());
        }
        Ok(state)
    }
    async fn push(&mut self, name: &str, v: serde_json::Value) -> Result<bool> {
        let mut events = vec![];
        if name.starts_with("chat") {
            let id = v["id"]
                .as_str()
                .ok_or(Error::Protocol("chat id"))?
                .to_owned();
            if !self.state.chats.contains_key(&id)
                || v.get("lastMessage").is_none()
                || v.get("unreadMessagesCounter").is_none()
            {
                self.poll(true).await?;
                return Ok(false);
            }
            let c: Chat = serde_json::from_value(v).map_err(|_| Error::Protocol("chat"))?;
            let Some(state) = self.sync_chat(c, &mut events).await? else {
                if !events.is_empty() {
                    self.save(events).await?;
                }
                return Ok(false);
            };
            if events
                .iter()
                .any(|e| matches!(e,Event::Message{message,..} if message.deal.is_some()))
            {
                let mut confirmed = vec![];
                let deals = self.deals(&mut confirmed, false).await?;
                Arc::get_mut(&mut self.state).unwrap().deals.extend(deals);
                confirmed.append(&mut events);
                events = confirmed;
            }
            Arc::get_mut(&mut self.state)
                .unwrap()
                .chats
                .insert(id, state);
        } else {
            let id = v["id"].as_str().ok_or(Error::Protocol("entity id"))?;
            let key = format!("{name}:{id}");
            let hash = format!("{:x}", Sha256::digest(v.to_string()));
            if self.state.versions.get(&key) == Some(&hash) {
                return Ok(false);
            }
            if name == "userUpdated" {
                if id != self.store.account.as_ref() {
                    return Ok(false);
                }
                events.push(Event::UserUpdated(
                    serde_json::from_value(v).map_err(|_| Error::Protocol("user"))?,
                ))
            } else {
                if v["user"]["id"] != self.store.account.as_ref() {
                    return Ok(false);
                }
                let item = serde_json::from_value(v).map_err(|_| Error::Protocol("item"))?;
                events.push(if name == "itemCreated" {
                    Event::ItemCreated(item)
                } else {
                    Event::ItemUpdated(item)
                })
            }
            let versions = &mut Arc::get_mut(&mut self.state).unwrap().versions;
            if versions.len() >= self.client.0.config.limit
                && !versions.contains_key(&key)
                && let Some(k) = versions.keys().next().cloned()
            {
                versions.remove(&k);
            }
            versions.insert(key, hash);
        }
        if !events.is_empty() {
            self.save(events).await?
        }
        Ok(name == "chatUpdated")
    }
}

#[cfg(test)]
mod tests;

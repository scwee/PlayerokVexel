//! Private JSON-lines RPC over stdin/stdout. No network listener and no raw GraphQL endpoint.
use playerok_sdk::*;
use serde_json::{Value, json};
use std::io::{self, Write};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::sync::mpsc;

fn emit(value: Value) -> io::Result<()> {
    let mut out = io::stdout().lock();
    serde_json::to_writer(&mut out, &value)?;
    out.write_all(b"\n")?;
    out.flush()
}
fn field<'a>(q: &'a Value, k: &'static str) -> Result<&'a str> {
    q[k].as_str()
        .filter(|v| !v.trim().is_empty())
        .ok_or(Error::Invalid(k))
}
fn number(q: &Value, key: &'static str) -> Result<Decimal> {
    field(q, key)?.parse().map_err(|_| Error::Invalid(key))
}
fn page<T: serde::Serialize>(p: Page<T>) -> Value {
    json!({"items":p.items,"next":p.end_cursor.filter(|_|p.has_next_page)})
}
async fn owned(c: &Client, id: &str) -> Result<Item> {
    let item = c
        .items()
        .get(id)
        .await?
        .ok_or(Error::Protocol("missing item"))?;
    if item.user.as_ref().map(|u| u.id.as_str()) != Some(c.account_id().await?) {
        return Err(Error::Forbidden);
    }
    Ok(item)
}
async fn paid(c: &Client, id: &str) -> Result<Deal> {
    let deal = c
        .deals()
        .get(id)
        .await?
        .ok_or(Error::Protocol("missing deal"))?;
    if deal.id != id
        || deal.direction.as_deref() != Some("OUT")
        || deal.status.as_deref() != Some("PAID")
        || deal.has_problem != Some(false)
        || deal.seller().map(|u| u.id.as_str()) != Some(c.account_id().await?)
    {
        return Err(Error::Forbidden);
    }
    Ok(deal)
}

async fn call(c: &Client, q: &Value) -> Result<Value> {
    let key = || field(q, "key");
    macro_rules! list {
        ($builder:expr) => {{
            let mut list = $builder.first(6);
            if let Some(after) = q["after"].as_str() {
                list = list.after(after);
            }
            page(list.send().await?)
        }};
    }
    Ok(match field(q, "op")? {
        "profile" => json!(c.profile().get().await?),
        "balance" => json!(c.profile().balance().await?),
        "chats" => list!(c.chats().list()),
        "messages" => list!(c.messages().list(key()?)),
        "deals" => list!(c.deals().list()),
        "deal" => json!(c.deals().get(key()?).await?),
        "items" => list!(c.items().mine()),
        "item" => json!(owned(c, key()?).await?),
        "reviews" => list!(c.reviews().list()),
        "send" => json!(
            c.messages()
                .send(key()?, Some(field(q, "text")?), None)
                .await?
                .id
        ),
        "read" => json!(c.chats().mark_read_if_needed(key()?).await?),
        "sent" => {
            let d = paid(c, key()?).await?;
            let result = c.deals().update_status(&d.id, DealStatus::Sent).await?;
            if result.id != d.id || result.status.as_deref() != Some("SENT") {
                return Err(Error::UnknownMutationResult("updateDeal"));
            }
            json!(true)
        }
        "deliver" => {
            let d = paid(c, key()?).await?;
            if d.item.as_ref().map(|i| i.id.as_str()) != Some(field(q, "item")?) {
                return Err(Error::Forbidden);
            }
            let chat = d.chat.ok_or(Error::Protocol("missing chat"))?;
            json!(
                c.messages()
                    .send(&chat.id, Some(field(q, "text")?), None)
                    .await?
                    .id
            )
        }
        "priorities" | "raise" => {
            let item = owned(c, key()?).await?;
            let prices = c
                .items()
                .priorities(&item.id, item.price.ok_or(Error::Protocol("price"))?)
                .await?;
            if q["op"] == "priorities" {
                json!(prices)
            } else {
                let target = field(q, "priority")?;
                let expected = number(q, "cost")?;
                if item.status.as_deref() != Some("APPROVED")
                    || expected < Decimal::ZERO
                    || !prices
                        .iter()
                        .any(|p| p.id == target && p.price == Some(expected))
                {
                    return Err(Error::Forbidden);
                }
                let options = PublishItem {
                    priority_status_id: Some(target.to_owned()),
                    ..Default::default()
                };
                json!(c.items().raise_priority(&item.id, &options).await?.id)
            }
        }
        "restore" | "publish" => {
            let item = owned(c, key()?).await?;
            if q["op"] == "restore" && !matches!(item.status.as_deref(), Some("SOLD" | "EXPIRED")) {
                return Err(Error::Forbidden);
            }
            json!(
                c.items()
                    .publish(&item.id, &PublishItem::default())
                    .await?
                    .id
            )
        }
        "price" => {
            let item = owned(c, key()?).await?;
            let change = UpdateItem {
                price: Field::Set(number(q, "price")?),
                ..Default::default()
            };
            json!(c.items().update(&item.id, &change, vec![]).await?.id)
        }
        "claimed" => json!(
            c.claimed_events()
                .await?
                .into_iter()
                .map(|d| d.key)
                .collect::<Vec<_>>()
        ),
        "resolve" => {
            let k = key()?;
            let d = c
                .claimed_events()
                .await?
                .into_iter()
                .find(|d| d.key == k)
                .ok_or(Error::Invalid("event"))?;
            d.ack().await?;
            json!(true)
        }
        _ => return Err(Error::Invalid("operation")),
    })
}
fn error(e: &Error) -> &'static str {
    match e {
        Error::Authentication => "auth",
        Error::Forbidden => "denied",
        Error::RateLimited => "limit",
        Error::UnknownMutationResult(_) => "unknown",
        Error::Invalid(_) => "invalid",
        Error::Storage => "storage",
        Error::Overflow => "overflow",
        Error::Transport => "network",
        _ => "protocol",
    }
}

async fn run() -> std::result::Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder()
        .cookies_file(std::env::var_os("VEXEL_COOKIES").ok_or("cookies")?)
        .storage(Storage::Sqlite(
            std::env::var_os("VEXEL_DB").ok_or("db")?.into(),
        ))
        .mark_read_on_start(false)
        .include_reviews(true)
        .build()
        .await?;
    let account = client.account_id().await?;
    emit(json!({"account":account}))?;
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    let mut listener = None;
    let (tx, rx) = mpsc::channel::<(String, bool)>(1);
    let mut receiver = Some(rx);
    while let Some(line) = lines.next_line().await? {
        let q: Value = serde_json::from_str(&line)?;
        let result = match q["op"].as_str() {
            Some("listen") if listener.is_none() => {
                let mut stream = client.events().await?;
                let mut rx = receiver.take().ok_or("already listening")?;
                listener = Some(tokio::spawn(async move {
                    while let Some(next) = stream.next().await {
                        match next {
                            Ok(d) => {
                                if emit(json!({"event":d.event,"key":d.key})).is_err() {
                                    return;
                                }
                                if !d.key.is_empty() {
                                    let Some((key, confirm)) = rx.recv().await else {
                                        break;
                                    };
                                    if key != d.key || (confirm && d.ack().await.is_err()) {
                                        break;
                                    }
                                }
                            }
                            Err(e) => {
                                if emit(json!({"warning":error(&e)})).is_err() {
                                    return;
                                }
                            }
                        }
                    }
                    let _ = emit(json!({"stopped":true}));
                }));
                Ok(json!(true))
            }
            Some("ack" | "defer") if listener.is_some() => {
                let k = field(&q, "key")?;
                tx.send((k.to_owned(), q["op"] == "ack")).await?;
                Ok(json!(true))
            }
            Some("quit") => break,
            _ => call(&client, &q).await,
        };
        let response = match result {
            Ok(data) => json!({"id":q["id"],"result":data}),
            Err(e) => json!({"id":q["id"],"error":error(&e)}),
        };
        emit(response)?;
    }
    if let Some(worker) = listener {
        worker.abort();
        let _ = worker.await;
    }
    Ok(())
}
#[tokio::main]
async fn main() {
    if let Err(e) = run().await {
        let reason = e.downcast_ref::<Error>().map(error).unwrap_or("bridge");
        let _ = emit(json!({"fatal":reason}));
        std::process::exit(1)
    }
}

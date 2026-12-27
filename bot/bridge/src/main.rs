//! Private JSON-lines RPC over stdin/stdout. No network listener and no raw GraphQL endpoint.
use base64::{Engine as _, engine::general_purpose::STANDARD};
use playerok_sdk::*;
use serde_json::{Value, json};
use std::io::{self, IsTerminal, Write};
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
fn stats_page<T: serde::Serialize>(p: Page<T>) -> Result<Value> {
    let next = if p.has_next_page {
        Some(
            p.end_cursor
                .filter(|s| !s.is_empty())
                .ok_or(Error::Protocol("missing stats cursor"))?,
        )
    } else {
        None
    };
    Ok(json!({"items":p.items, "next":next, "total":p.total_count}))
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
fn check_paid(deal: &Deal, id: &str, account: &str) -> Result<()> {
    if deal.id != id
        || deal.direction.as_deref() != Some("OUT")
        || deal.status.as_deref() != Some("PAID")
        || deal.has_problem != Some(false)
        || deal.seller().map(|u| u.id.as_str()) != Some(account)
    {
        return Err(Error::Forbidden);
    }
    Ok(())
}
async fn paid(c: &Client, id: &str) -> Result<Deal> {
    let deal = c
        .deals()
        .get(id)
        .await?
        .ok_or(Error::Protocol("missing deal"))?;
    check_paid(&deal, id, c.account_id().await?)?;
    Ok(deal)
}

fn check_refund(deal: &Deal, q: &Value) -> Result<()> {
    let item = deal.item.as_ref().ok_or(Error::Forbidden)?;
    let price = number(q, "price")?;
    if price <= Decimal::ZERO
        || price.round_dp(2) != price
        || item.price != Some(price)
        || item.id != field(q, "item")?
        || deal.chat.as_ref().map(|chat| chat.id.as_str()) != Some(field(q, "chat")?)
        || deal.buyer().map(|user| user.id.as_str()) != Some(field(q, "buyer")?)
    {
        return Err(Error::Forbidden);
    }
    Ok(())
}

fn confirmed_status(result: &Deal, id: &str, status: &str) -> Result<Value> {
    if result.id != id || result.status.as_deref() != Some(status) {
        return Err(Error::UnknownMutationResult("updateDeal"));
    }
    Ok(json!(true))
}

fn upload(q: &Value, image_only: bool) -> Result<Upload> {
    let encoded = field(q, "file")?;
    if encoded.len() > 7_000_000 {
        return Err(Error::Invalid("file"));
    }
    let bytes = STANDARD
        .decode(encoded)
        .map_err(|_| Error::Invalid("file"))?;
    if bytes.is_empty() || bytes.len() > 5 * 1024 * 1024 {
        return Err(Error::Invalid("file"));
    }
    let (name, mime) = match field(q, "mime")? {
        "image/jpeg" if bytes.starts_with(&[255, 216, 255]) => ("photo.jpg", "image/jpeg"),
        "image/png" if bytes.starts_with(b"\x89PNG\r\n\x1a\n") => ("photo.png", "image/png"),
        "image/webp" if bytes.starts_with(b"RIFF") && bytes.get(8..12) == Some(b"WEBP") => {
            ("photo.webp", "image/webp")
        }
        "application/pdf" if !image_only && bytes.starts_with(b"%PDF-") => {
            ("document.pdf", "application/pdf")
        }
        "text/plain" if !image_only && std::str::from_utf8(&bytes).is_ok() => {
            ("document.txt", "text/plain")
        }
        _ => return Err(Error::Invalid("mime")),
    };
    Ok(Upload {
        name: name.into(),
        mime: mime.into(),
        bytes,
    })
}

fn pairs(q: &Value, key: &'static str) -> Result<Vec<FieldValue>> {
    q[key]
        .as_object()
        .ok_or(Error::Invalid(key))?
        .iter()
        .map(|(id, v)| {
            let value = v
                .as_str()
                .filter(|v| !v.trim().is_empty())
                .ok_or(Error::Invalid(key))?;
            Ok(FieldValue {
                id: id.clone(),
                value: value.to_owned(),
            })
        })
        .collect()
}

fn lot_price(q: &Value) -> Result<Decimal> {
    let price = number(q, "price")?;
    if price <= Decimal::ZERO || price.round_dp(2) != price {
        return Err(Error::Invalid("price"));
    }
    Ok(price)
}

async fn call(c: &Client, q: &Value) -> Result<Value> {
    let key = || field(q, "key");
    macro_rules! list {
        ($builder:expr) => {
            page(list!($builder, 6))
        };
        ($builder:expr, $size:literal) => {{
            let mut list = $builder.first($size);
            if let Some(after) = q["after"].as_str() {
                list = list.after(after);
            }
            list.send().await?
        }};
    }
    Ok(match field(q, "op")? {
        "profile" => json!(c.profile().get().await?),
        "balance" => json!(c.profile().balance().await?),
        "seller_history" => stats_page(list!(c.deals().seller_history(), 100))?,
        "seller_credits" => stats_page(list!(c.finance().seller_credits(), 100))?,
        "chats" => list!(c.chats().list()),
        "messages" => list!(c.messages().list(key()?)),
        "deals" => list!(c.deals().list()),
        "deal" => json!(c.deals().get(key()?).await?),
        "games" => list!(c.catalog().games().filter(GameFilter {
            name: Field::Set(key()?.to_owned())
        })),
        "game" => json!(c.catalog().game(key()?).await?),
        "category" => json!(c.catalog().category(key()?).await?),
        "methods" => list!(c.catalog().obtaining_types(key()?)),
        "fields" => list!(
            c.catalog()
                .data_fields(key()?)
                .obtaining_type(field(q, "method")?)
        ),
        "draft" => {
            let item = CreateItem {
                game_category_id: key()?.to_owned(),
                name: field(q, "name")?.to_owned(),
                description: field(q, "description")?.to_owned(),
                price: lot_price(q)?,
                obtaining_type_id: Some(field(q, "method")?.to_owned()),
                attributes: pairs(q, "attributes")?,
                data_fields: pairs(q, "fields")?,
                comment: None,
            };
            json!(c.items().create(item, vec![upload(q, true)?]).await?.id)
        }
        "items" => list!(c.items().mine()),
        "item" => json!(owned(c, key()?).await?),
        "reviews" => list!(c.reviews().list()),
        "send" => json!(
            c.messages()
                .send(
                    key()?,
                    q["text"].as_str().filter(|v| !v.trim().is_empty()),
                    if q["file"].is_null() {
                        None
                    } else {
                        Some(upload(q, false)?)
                    }
                )
                .await?
                .id
        ),
        "read" => json!(c.chats().mark_read_if_needed(key()?).await?),
        "sent" => {
            let d = paid(c, key()?).await?;
            let result = c.deals().update_status(&d.id, DealStatus::Sent).await?;
            confirmed_status(&result, &d.id, "SENT")?
        }
        "refund" => {
            let d = paid(c, key()?).await?;
            check_refund(&d, q)?;
            let result = c
                .deals()
                .update_status(&d.id, DealStatus::RolledBack)
                .await?;
            confirmed_status(&result, &d.id, "ROLLED_BACK")?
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
            let mut options = PublishItem::default();
            if q["op"] == "restore" {
                if !matches!(item.status.as_deref(), Some("SOLD" | "EXPIRED")) {
                    return Err(Error::Forbidden);
                }
            } else {
                let price = lot_price(q)?;
                let target = field(q, "priority")?;
                let cost = number(q, "cost")?;
                if item.price != Some(price)
                    || item.status.as_deref() != Some(field(q, "status")?)
                    || item.name.as_deref() != Some(field(q, "name")?)
                    || item.may_be_published == Some(false)
                    || item.status.as_deref() == Some("APPROVED")
                    || cost < Decimal::ZERO
                    || !c
                        .items()
                        .priorities(&item.id, price)
                        .await?
                        .iter()
                        .any(|p| p.id == target && p.price == Some(cost))
                {
                    return Err(Error::Forbidden);
                }
                options.priority_status_id = Some(target.to_owned());
            }
            json!(c.items().publish(&item.id, &options).await?.id)
        }
        "price" | "edit" => {
            let item = owned(c, key()?).await?;
            let mut change = UpdateItem::default();
            if q["op"] == "price" {
                change.price = Field::Set(lot_price(q)?);
            } else {
                let value = Field::Set(field(q, "value")?.to_owned());
                match field(q, "field")? {
                    "name" => change.name = value,
                    "description" => change.description = value,
                    _ => return Err(Error::Invalid("field")),
                }
            }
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

// A candidate session has no stream, SQLite access, or mutation dispatcher.
async fn preview() -> std::result::Result<(), Box<dyn std::error::Error>> {
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    let header = lines.next_line().await?.ok_or(Error::Authentication)?;
    let client = Client::builder()
        .cookies(header)
        .track_session_updates(true)
        .attempts(1)
        .timeout(std::time::Duration::from_secs(12))
        .build()
        .await?;
    let viewer = client.profile().get().await?;
    let details = match client.users().get(&viewer.id).await {
        Ok(Some(user)) if user.id == viewer.id => Some(user),
        Ok(Some(_)) | Err(Error::Authentication) => return Err(Error::Authentication.into()),
        _ => None,
    };
    let balance = match client.profile().balance().await {
        Ok(Some(v)) => Some(v),
        Err(Error::Authentication) => return Err(Error::Authentication.into()),
        _ => viewer.balance,
    };
    let profile = details
        .as_ref()
        .and_then(|u| u.profile.as_ref())
        .or(viewer.profile.as_ref());
    let update = client.accept_session_change(&viewer.id).await?;
    emit(json!({
        "id":viewer.id,
        "username":viewer.username,
        "rating":details.as_ref().and_then(|u|u.rating).or_else(||profile.and_then(|p|p.rating)),
        "reviews":details.as_ref().and_then(|u|u.testimonial_counter)
            .or_else(||profile.and_then(|p|p.testimonial_counter)),
        "balance":balance.as_ref().and_then(|b|b.value),
        "withdrawable":balance.and_then(|b|b.withdrawable),
        "sessionUpdate":update
    }))?;
    Ok(())
}

async fn run() -> std::result::Result<(), Box<dyn std::error::Error>> {
    // This private channel may carry verified session changes to the parent process.
    if std::io::stdout().is_terminal() || std::io::stdin().is_terminal() {
        return Err("pipes required".into());
    }
    if std::env::args().nth(1).as_deref() == Some("--preview") {
        return preview().await;
    }
    let client = Client::builder()
        .cookies_file(std::env::var_os("VEXEL_COOKIES").ok_or("cookies")?)
        .storage(Storage::Sqlite(
            std::env::var_os("VEXEL_DB").ok_or("db")?.into(),
        ))
        .mark_read_on_start(false)
        .track_session_updates(true)
        .include_reviews(true)
        .build()
        .await?;
    let account = client.account_id().await?;
    let update = client.accept_session_change(account).await?;
    emit(json!({"account":account,"sessionUpdate":update}))?;
    let renewal = tokio::spawn(renew(client.clone(), account.to_owned()));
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
    renewal.abort();
    let _ = renewal.await;
    if let Ok(Some(update)) = client.accept_session_change(account).await {
        emit(json!({"account":account, "sessionUpdate":update}))?;
    }
    Ok(())
}

async fn renew(client: Client, account: String) {
    loop {
        client.session_changed().await;
        let frame = match client.accept_session_change(&account).await {
            Ok(Some(change)) => json!({"sessionUpdate":change, "account":account}),
            Ok(None) => continue,
            Err(Error::Authentication) => {
                let _ = emit(json!({"fatal":"auth"}));
                return;
            }
            Err(_) => json!({"warning":"renewal"}),
        };
        if emit(frame).is_err() {
            return;
        }
    }
}
#[tokio::main]
async fn main() {
    if let Err(e) = run().await {
        let reason = e.downcast_ref::<Error>().map(error).unwrap_or("bridge");
        let _ = emit(json!({"fatal":reason}));
        std::process::exit(1)
    }
}

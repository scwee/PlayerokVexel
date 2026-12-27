use crate::*;
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use std::time::Duration;
use tokio::{
    sync::mpsc::Sender,
    time::{Instant, sleep, sleep_until, timeout},
};
use tokio_tungstenite::{
    connect_async,
    tungstenite::{Message, client::IntoClientRequest},
};
const OPS: [&str; 6] = [
    "chatUpdated",
    "chatMarkedAsRead",
    "chatCreated",
    "itemUpdated",
    "itemCreated",
    "userUpdated",
];
pub(crate) enum Frame {
    Data(&'static str, Value),
    Gap,
    Connected,
}
pub(crate) async fn run(client: Client, account: String, tx: Sender<Frame>) {
    let mut delay = 1;
    while !tx.is_closed() {
        let start = Instant::now();
        let _ = connection(&client, &account, &tx).await;
        if tx.send(Frame::Gap).await.is_err() {
            break;
        }
        if start.elapsed() > Duration::from_secs(30) {
            delay = 1
        }
        sleep(Duration::from_millis(
            delay * 1000 + rand::random_range(0..=500),
        ))
        .await;
        delay = (delay * 2).min(30);
    }
}
async fn connection(client: &Client, account: &str, tx: &Sender<Frame>) -> Result<()> {
    let mut request = client
        .0
        .endpoint
        .replacen("http", "ws", 1)
        .into_client_request()
        .map_err(|_| Error::Transport)?;
    let handshake = client.session_request().await?;
    let headers = request.headers_mut();
    headers.insert("cookie", client.0.cookies.header());
    for (k, v) in [
        ("origin", "https://playerok.com"),
        ("sec-websocket-protocol", "graphql-transport-ws"),
        ("x-gql-op", "chatUpdated"),
        ("x-apollo-operation-name", "chatUpdated"),
        ("x-gql-path", "/"),
    ] {
        headers.insert(k, v.parse().unwrap());
    }
    let secs = Duration::from_secs;
    let (mut ws, response) = timeout(secs(15), connect_async(request))
        .await
        .map_err(|_| Error::Transport)?
        .map_err(|_| Error::Transport)?;
    client.0.cookies.observe(response.headers());
    drop(handshake);
    macro_rules! send {
        ($v:expr) => {
            timeout(secs(10), ws.send(Message::Text($v.to_string().into())))
                .await
                .map_err(|_| Error::Transport)?
                .map_err(|_| Error::Transport)?
        };
    }
    send!(json!({"type":"connection_init","payload":{"x-gql-op":"ws-subscription"}}));
    let mut active = false;
    let mut ping = Instant::now() + secs(15);
    let mut waiting = false;
    loop {
        let msg = tokio::select! {
            _ = sleep_until(ping) => {
                if !active || waiting { return Err(Error::Transport) }
                send!(json!({"type":"ping"}));
                waiting = true;
                ping = Instant::now() + secs(10);
                continue
            }
            m = ws.next() => m
        };
        let data = match msg {
            Some(Ok(Message::Text(t))) => t,
            Some(Ok(Message::Ping(_))) => {
                ws.flush().await.map_err(|_| Error::Transport)?;
                continue;
            }
            Some(Ok(Message::Pong(_))) => continue,
            _ => return Err(Error::Transport),
        };
        let mut v: Value = serde_json::from_str(&data).map_err(|_| Error::Protocol("ws"))?;
        match v["type"].as_str() {
            Some("connection_ack") if !active => {
                for name in OPS {
                    let (query, _) = operation(name);
                    let mut vars = if name == "userUpdated" {
                        json!({"userId":account})
                    } else {
                        json!({"filter":{"userId":account}})
                    };
                    if query.contains("$showForbiddenImage") {
                        vars["showForbiddenImage"] = json!(true);
                    }
                    send!(
                        json!({"type":"subscribe","id":name,"payload":{"operationName":name,"variables":vars,"query":query}})
                    );
                }
                active = true;
                ping = Instant::now() + secs(25);
                tx.try_send(Frame::Connected).map_err(|_| Error::Overflow)?;
            }
            Some("ping") => send!(json!({"type":"pong","payload":v["payload"]})),
            Some("pong") if waiting => {
                waiting = false;
                ping = Instant::now() + secs(25)
            }
            Some("next") if active => {
                let name = OPS
                    .into_iter()
                    .find(|n| v["id"] == *n)
                    .ok_or(Error::Protocol("subscription id"))?;
                if v["payload"]["errors"]
                    .as_array()
                    .is_some_and(|e| !e.is_empty())
                {
                    return Err(Error::Protocol(name));
                }
                let value = v["payload"]["data"][name].take();
                if !value.is_object() {
                    return Err(Error::Protocol(name));
                }
                tx.try_send(Frame::Data(name, value))
                    .map_err(|_| Error::Overflow)?;
            }
            Some("error" | "complete") => return Err(Error::Protocol("subscription")),
            _ => {}
        }
    }
}

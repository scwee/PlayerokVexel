use axum::{
    Json, Router,
    extract::{
        State,
        ws::{Message, WebSocketUpgrade},
    },
    http::HeaderMap,
    response::{IntoResponse, Response},
    routing::get,
};
use playerok_sdk::*;
use serde_json::{Value, json};
use std::{
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

async fn endpoint(
    State(counter): State<Arc<AtomicUsize>>,
    headers: HeaderMap,
    ws: std::result::Result<
        WebSocketUpgrade,
        axum::extract::ws::rejection::WebSocketUpgradeRejection,
    >,
) -> Response {
    if let Ok(ws) = ws {
        return ws
            .protocols(["graphql-transport-ws"])
            .on_upgrade(move |socket| session(socket, counter));
    }
    let op = headers["x-gql-op"].to_str().unwrap();
    let page = json!({"edges":[],"pageInfo":{"hasNextPage":false}});
    let response = match op {
        "viewer" => json!({"viewer":{"id":"a"}}),
        "deals" => json!({"deals":page}),
        "userChats" => json!({"chats":page}),
        _ => unreachable!(),
    };
    Json(json!({"data":response})).into_response()
}
#[tokio::test]
async fn multiplex_ping_dedup_and_reconnect() -> Result<()> {
    let counter = Arc::new(AtomicUsize::new(0));
    let router = Router::new()
        .route("/graphql", get(endpoint))
        .with_state(counter.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    let client = Client::builder()
        .local_endpoint(addr)
        .token("test")
        .request_spacing(Duration::ZERO)
        .build()
        .await?;
    let mut stream = client.events().await?;
    let mut updates = 0;
    tokio::time::timeout(Duration::from_secs(12), async {
        loop {
            match stream.next().await.unwrap().unwrap().event {
                Event::UserUpdated(_) => updates += 1,
                Event::Gap { .. } if counter.load(Ordering::SeqCst) >= 2 => break,
                _ => {}
            }
        }
    })
    .await
    .unwrap();
    assert_eq!(updates, 1);
    stream.close().await;
    Ok(())
}

async fn session(mut socket: axum::extract::ws::WebSocket, counter: Arc<AtomicUsize>) {
    let first = socket.recv().await.unwrap().unwrap();
    assert!(first.to_text().unwrap().contains("connection_init"));
    let frame = |value: Value| Message::Text(value.to_string().into());
    socket
        .send(frame(json!({"type":"connection_ack"})))
        .await
        .unwrap();
    let mut ops = std::collections::HashSet::new();
    for _ in 0..6 {
        let msg = socket.recv().await.unwrap().unwrap();
        let v: Value = serde_json::from_str(msg.to_text().unwrap()).unwrap();
        assert_eq!(v["type"], "subscribe");
        ops.insert(v["id"].as_str().unwrap().to_owned());
    }
    assert_eq!(ops.len(), 6);
    counter.fetch_add(1, Ordering::SeqCst);
    socket.send(frame(json!({"type":"ping"}))).await.unwrap();
    assert!(
        socket
            .recv()
            .await
            .unwrap()
            .unwrap()
            .to_text()
            .unwrap()
            .contains("pong")
    );
    for _ in 0..2 {
        let update = json!({"id":"userUpdated","type":"next","payload":{
            "data":{"userUpdated":{"id":"a","username":"new"}}
        }});
        socket.send(frame(update)).await.unwrap();
    }
    socket.send(Message::Close(None)).await.unwrap();
}

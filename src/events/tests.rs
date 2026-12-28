use super::*;
use serde_json::{Value, json};
use std::sync::Mutex;
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    net::TcpListener,
};

// A real HTTP boundary with synthetic, account-free GraphQL responses.
async fn fixture(handler: impl Fn(&str, Value) -> (u16, Value) + Send + 'static) -> Client {
    let service = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = service.local_addr().unwrap();
    tokio::spawn(async move {
        while let Ok((stream, _)) = service.accept().await {
            let mut reader = BufReader::new(stream);
            let mut line = String::new();
            reader.read_line(&mut line).await.unwrap();
            let url = reqwest::Url::parse(&format!(
                "http://localhost{}",
                line.split_whitespace().nth(1).unwrap()
            ))
            .unwrap();
            let pairs: HashMap<_, _> = url.query_pairs().collect();
            let vars = serde_json::from_str(&pairs["variables"]).unwrap();
            let (status, result) = handler(&pairs["operationName"], vars);
            loop {
                line.clear();
                if reader.read_line(&mut line).await.unwrap() == 0 || line == "\r\n" {
                    break;
                }
            }
            let body = json!({"data":result}).to_string();
            let response = format!(
                "HTTP/1.1 {status} Result\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let _ = reader.into_inner().write_all(response.as_bytes()).await;
        }
    });
    let client = Client::builder()
        .token("fixture")
        .local_endpoint(addr)
        .attempts(1)
        .request_spacing(Duration::ZERO)
        .include_reviews(true)
        .websocket(false)
        .build()
        .await
        .unwrap();
    client.0.identity.set("seller".into()).unwrap();
    client
}

fn page(items: Vec<Value>, next: Option<usize>) -> Value {
    let edges: Vec<_> = items.into_iter().map(|node| json!({"node":node})).collect();
    json!({"edges":edges,"pageInfo":{"hasNextPage":next.is_some(),"endCursor":next.map(|n|n.to_string())}})
}

async fn engine(client: Client) -> (Engine, mpsc::Receiver<Result<Delivery>>) {
    let (tx, rx) = mpsc::channel(64);
    let store = Store::open(&client).await.unwrap();
    (
        Engine {
            client,
            store,
            tx,
            state: Arc::default(),
            recent: HashSet::new(),
            synced: false,
            reviews_failed: false,
            history: History::default(),
            broken_chats: HashSet::new(),
        },
        rx,
    )
}

#[tokio::test]
async fn large_history_rechecks_open_deals_without_rescanning_closed_pages() {
    let calls = Arc::new(Mutex::new(Vec::new()));
    let log = calls.clone();
    let client=fixture(move |op,v|{
        log.lock().unwrap().push(op.to_string());
        assert!(v.get("sort").is_none());
        if op=="deal" {
            return (200,json!({"deal":{"id":v["id"],"status":"PAID"}}));
        }
        let start=v["pagination"]["after"].as_str().map_or(0,|s|s.parse::<usize>().unwrap());
        let end=(start+100).min(5001);
        let rows=(start..end).map(|id|json!({"id":id.to_string(),"status":if id==5000 {"PENDING"} else {"CONFIRMED"}})).collect();
        (200,json!({op:page(rows,(end<5001).then_some(end))}))
    }).await;
    let (mut worker, mut events) = engine(client).await;
    worker.poll(false).await.unwrap();
    assert_eq!(worker.state.deals.len(), 5001);
    assert_eq!(worker.state.reviews.as_ref().unwrap().len(), 5001);
    assert!(matches!(
        events.try_recv().unwrap().unwrap().event,
        Event::Synchronized {
            reviews_available: true
        }
    ));
    assert!(events.try_recv().is_err());
    calls.lock().unwrap().clear();
    worker.poll(false).await.unwrap();
    assert!(calls.lock().unwrap().len() <= 5);
    assert!(matches!(
        events.try_recv().unwrap().unwrap().event,
        Event::DealUpdated(_)
    ));
    assert!(matches!(events.try_recv().unwrap().unwrap().event,Event::DealPaid(d) if d.id=="5000"));
    assert_eq!(worker.state.deals.len(), 5001);
    assert_eq!(worker.state.reviews.as_ref().unwrap().len(), 5001);
    worker.poll(false).await.unwrap();
    assert!(events.try_recv().is_err());
}

#[tokio::test]
async fn first_poll_reaches_ready_and_full_poll_reconciles_old_reviews() {
    let client = fixture(|op, v| {
        let data = match op {
            "deals" => page(vec![], None),
            "userChats" => return (200, json!({"chats":page(vec![],None)})),
            "testimonials" if v["pagination"]["after"].is_null() => page(
                (0..100).map(|id| json!({"id":id.to_string()})).collect(),
                Some(100),
            ),
            "testimonials" => page(vec![json!({"id":"old","text":"edited"})], None),
            _ => panic!("unexpected operation"),
        };
        (200, json!({op:data}))
    })
    .await;
    let mut stream = client.events().await.unwrap();
    let ready = tokio::time::timeout(Duration::from_secs(5), async {
        while let Some(delivery) = stream.next().await {
            if matches!(delivery.unwrap().event, Event::Ready) {
                return true;
            }
        }
        false
    })
    .await
    .unwrap();
    assert!(ready);
    stream.close().await;

    let (mut worker, mut events) = engine(client).await;
    worker.poll(false).await.unwrap();
    let _ = events.try_recv().unwrap();
    Arc::get_mut(&mut worker.state)
        .unwrap()
        .reviews
        .as_mut()
        .unwrap()
        .insert("old".into(), "previous".into());
    worker.poll(false).await.unwrap();
    assert!(events.try_recv().is_err());
    worker.history.reviews = None;
    worker.poll(false).await.unwrap();
    assert!(
        matches!(events.try_recv().unwrap().unwrap().event,Event::ReviewUpdated(review) if review.id=="old")
    );
}

#[tokio::test]
async fn broken_chat_does_not_lose_deals_or_move_its_cursor() {
    let bad = Arc::new(std::sync::atomic::AtomicU16::new(503));
    let status = bad.clone();
    let client=fixture(move|op,v|{
        match op {
            "deals" => (200,json!({"deals":page(vec![json!({"id":"paid","status":"PAID"})],None)})),
            "testimonials" => (200,json!({"testimonials":page(vec![],None)})),
            "userChats" => (200,json!({"chats":page(["broken","fine"].iter().map(|id|json!({"id":id,"lastMessage":{"id":"new"}})).collect(),None)})),
            "chatMessages" => {
                let code=if v["filter"]["chatId"]=="broken" {status.load(Ordering::Relaxed)} else {200};
                (code,json!({"chatMessages":page(vec![json!({"id":"new"}),json!({"id":"old"})],None)}))
            }
            _=>panic!("unexpected operation"),
        }
    }).await;
    let (mut worker, mut events) = engine(client).await;
    let state = Arc::get_mut(&mut worker.state).unwrap();
    state.initialized = true;
    for key in ["broken", "fine"] {
        state.chats.insert(
            key.into(),
            ChatState {
                last: Some("old".into()),
                unread: None,
            },
        );
    }
    worker.poll(true).await.unwrap();
    let mut keys = vec![];
    while let Ok(event) = events.try_recv() {
        let d = event.unwrap();
        assert!(!matches!(d.event,Event::ChatUpdated(ref c) if c.id=="broken"));
        keys.push(d.key);
    }
    assert!(keys.contains(&"paid:paid".to_string()));
    assert!(keys.contains(&"message:fine:new".to_string()));
    assert_eq!(worker.state.chats["broken"].last.as_deref(), Some("old"));
    worker.poll(true).await.unwrap();
    assert!(events.try_recv().is_err());
    bad.store(401, Ordering::Relaxed);
    assert!(matches!(
        worker.poll(true).await,
        Err(Error::Authentication)
    ));
    bad.store(200, Ordering::Relaxed);
    worker.poll(true).await.unwrap();
    assert_eq!(worker.state.chats["broken"].last.as_deref(), Some("new"));
    assert!(
        matches!(events.try_recv().unwrap().unwrap().event,Event::ChatUpdated(c) if c.id=="broken")
    );
    assert_eq!(
        events.try_recv().unwrap().unwrap().key,
        "message:broken:new"
    );
    assert!(events.try_recv().is_err());
}

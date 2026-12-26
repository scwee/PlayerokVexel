use axum::{
    Json, Router,
    body::Bytes,
    extract::{Query, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::any,
};
use futures_util::{TryStreamExt, pin_mut};
use playerok_sdk::*;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering::SeqCst},
    },
    time::Duration,
};

#[derive(Default)]
struct Mock {
    phase: AtomicUsize,
    calls: Mutex<Vec<(String, Value)>>,
}
impl Mock {
    fn count(&self, name: &str) -> usize {
        self.calls
            .lock()
            .unwrap()
            .iter()
            .filter(|(op, _)| op == name)
            .count()
    }
}
fn page(nodes: Vec<Value>) -> Value {
    json!({"edges":nodes.into_iter().map(|n|json!({"node":n})).collect::<Vec<_>>(),"pageInfo":{"hasNextPage":false}})
}
async fn handler(
    State(s): State<Arc<Mock>>,
    headers: HeaderMap,
    Query(params): Query<HashMap<String, String>>,
    body: Bytes,
) -> Response {
    let op = headers["x-gql-op"].to_str().unwrap();
    assert_eq!(headers["cookie"], "token=test");
    let phase = s.phase.load(SeqCst);
    let vars: Value = if let Some(v) = params.get("variables") {
        serde_json::from_str(v).unwrap()
    } else if headers["content-type"]
        .to_str()
        .unwrap()
        .starts_with("multipart")
    {
        let raw = String::from_utf8_lossy(&body);
        if matches!(op, "createItem" | "updateItem") {
            let part = |name: &str| -> Value {
                let (_, rest) = raw.split_once(&format!("name=\"{name}\"")).unwrap();
                let (_, body) = rest.split_once("\r\n\r\n").unwrap();
                serde_json::from_str(body.lines().next().unwrap()).unwrap()
            };
            let field = if op == "createItem" {
                "attachments"
            } else {
                "addedAttachments"
            };
            let operations = part("operations");
            assert_eq!(operations["operationName"], op);
            assert_eq!(operations["variables"][field], json!([null, null]));
            assert_eq!(
                part("map"),
                json!({"0":[format!("variables.{field}.0")],"1":[format!("variables.{field}.1")]})
            );
            for i in 0..2 {
                assert!(raw.contains(&format!("name=\"{i}\"; filename=\"{i}.png\"")));
                assert!(raw.contains(&format!("image-{i}")));
            }
            operations["variables"].clone()
        } else {
            assert!(
                raw.contains("variables.file") && raw.contains("photo.png") && raw.contains("abc")
            );
            json!({})
        }
    } else {
        let mut payload: Value = serde_json::from_slice(&body).unwrap();
        assert!(payload["query"].is_string());
        payload["variables"].take()
    };
    s.calls.lock().unwrap().push((op.into(), vars.clone()));
    match phase {
        11 if op == "testimonials" => return StatusCode::SERVICE_UNAVAILABLE.into_response(),
        14 if op == "publishItem" || vars["id"] == "bad" => {
            return StatusCode::SERVICE_UNAVAILABLE.into_response();
        }
        3 => return StatusCode::SERVICE_UNAVAILABLE.into_response(),
        4 if params.contains_key("variables") => {
            return Json(json!({"errors":[{"extensions":{"code":"PERSISTED_QUERY_NOT_FOUND"}}]}))
                .into_response();
        }
        5 => return StatusCode::UNAUTHORIZED.into_response(),
        6 => return StatusCode::FORBIDDEN.into_response(),
        7 => return Json(json!({"data":{}})).into_response(),
        _ => (),
    }
    let chat = json!({"id":"c","unreadMessagesCounter":1,"lastMessage":{"id":if phase==1||phase==2{"new"}else{"old"}}});
    let (key, value) = match op {
        "viewer" => ("viewer", json!({"id":"u","username":"tester"})),
        "viewerBalance" => (
            "viewer",
            json!({"balance":{"available":"120.123456789012345678"}}),
        ),
        "viewerHasEnabledNotifications" => ("viewer", json!({"hasEnabledNotifications":false})),
        "userChats" if phase == 10 => {
            ("chats", json!({"edges":[],"pageInfo":{"hasNextPage":true}}))
        }
        "userChats" if phase == 8 => (
            "chats",
            json!({"edges":[],"pageInfo":{"endCursor":"repeat","hasNextPage":true}}),
        ),
        "userChats" if phase == 9 => ("chats", page(vec![chat, json!({"id":"c2"})])),
        "userChats" | "chats" => ("chats", page(vec![chat])),
        "chat" => ("chat", chat),
        "countChats" | "countDeals" => (op, json!(1)),
        "deals" => (
            op,
            page(vec![
                json!({"id":"d","status":if phase==1{"PAID"}else{"UNKNOWN_STATUS"}}),
            ]),
        ),
        "chatMessages" => (
            op,
            page(vec![
                json!({"id":"new"}),
                json!({"id":"middle"}),
                json!({"id":if phase==2{"older"}else{"old"}}),
            ]),
        ),
        "games" => (
            op,
            page(vec![json!({"id":"game","categories":[{"id":"category"}]})]),
        ),
        "GamePage" => ("game", json!({"id":"game","slug":"abc"})),
        "GamePageCategory" => ("gameCategory", json!({"id":"category"})),
        "gameCategoryObtainingTypes" | "gameCategoryDataFields" => {
            (op, page(vec![json!({"id":"field"})]))
        }
        "items" => (
            op,
            page(vec![
                json!({"id":"item","game":{"name":"game"},"price":12.5}),
            ]),
        ),
        "itemPriorityStatuses" => (op, json!([{"id":"priority","price":3.99}])),
        "testimonials" if phase == 13 => (
            op,
            page(vec![
                json!({"id":"review","rating":5}),
                json!({"id":"second","text":"ok"}),
            ]),
        ),
        "testimonials" => (
            op,
            page(vec![json!({"id":"review","rating":if phase==12{5}else{4}})]),
        ),
        "messageTemplates" | "chatAutoResponses" => (op, page(vec![])),
        "uploadChatImageIntoTemporaryStore" => (op, json!({"clientAttachmentId":"upload"})),
        _ => (op, json!({"id":"ok"})),
    };
    Json(json!({"data":{(key):value}})).into_response()
}
async fn server() -> (ClientBuilder, Arc<Mock>) {
    let s = Arc::new(Mock::default());
    let router = Router::new()
        .route("/graphql", any(handler))
        .with_state(s.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    (
        Client::builder()
            .token("test")
            .local_endpoint(addr)
            .request_spacing(Duration::ZERO)
            .poll_interval(Duration::from_millis(40))
            .websocket(false),
        s,
    )
}
async fn next(s: &mut EventStream) -> Delivery {
    tokio::time::timeout(Duration::from_secs(8), s.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap()
}
#[tokio::test]
async fn aliases_filters_and_precision() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    assert_eq!(
        c.profile()
            .balance()
            .await?
            .unwrap()
            .available
            .unwrap()
            .to_string(),
        "120.123456789012345678"
    );
    assert!(!c.profile().notifications_enabled().await?);
    let chats = c
        .chats()
        .list()
        .filter(ChatFilter {
            bookmarked: Field::Set(false),
            user_id: Field::Null,
            ..Default::default()
        })
        .send()
        .await?;
    assert_eq!(chats.items[0].id, "c");
    assert_eq!(
        s.calls.lock().unwrap().last().unwrap().1["filter"],
        json!({"bookmarked":false,"userId":null})
    );
    assert_eq!(s.count("viewer"), 0);
    c.chats().list().send().await?;
    c.deals().list().send().await?;
    assert_eq!(s.count("viewer"), 1);
    c.templates().list().send().await?;
    assert_eq!(
        s.calls.lock().unwrap().last().unwrap().1["filter"]["type"],
        "ACTIVE_DEAL_PROBLEM"
    );
    c.templates().list().kind("CUSTOM").send().await?;
    assert_eq!(
        s.calls.lock().unwrap().last().unwrap().1["filter"]["type"],
        "CUSTOM"
    );
    Ok(())
}
#[tokio::test]
async fn pagination_and_validation() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    assert!(c.chats().list().first(101).send().await.is_err());
    assert!(c.messages().send("c", None, None).await.is_err());
    assert!(s.calls.lock().unwrap().is_empty());
    let items: Vec<_> = c.chats().list().stream(1).try_collect().await?;
    assert_eq!(items.len(), 1);
    s.phase.store(8, SeqCst);
    let stream = c.chats().list().stream(4);
    pin_mut!(stream);
    assert!(matches!(stream.try_next().await, Err(Error::Protocol(_))));
    Ok(())
}
#[tokio::test]
async fn errors_retries_and_apq() -> Result<()> {
    let (b, s) = server().await;
    let c = b.attempts(2).build().await?;
    s.phase.store(4, SeqCst);
    c.profile().get().await?;
    assert_eq!(s.count("viewer"), 2);
    s.phase.store(3, SeqCst);
    assert!(c.profile().get().await.is_err());
    assert_eq!(s.count("viewer"), 4);
    assert!(matches!(
        c.chats().mark_read("c").await,
        Err(Error::UnknownMutationResult(_))
    ));
    assert_eq!(s.count("markChatAsRead"), 1);
    s.phase.store(5, SeqCst);
    assert!(matches!(
        c.profile().get().await,
        Err(Error::Authentication)
    ));
    s.phase.store(6, SeqCst);
    assert!(matches!(c.profile().get().await, Err(Error::Forbidden)));
    s.phase.store(7, SeqCst);
    assert!(matches!(
        c.messages().remove("m").await,
        Err(Error::UnknownMutationResult(_))
    ));
    Ok(())
}
#[tokio::test]
async fn operations() -> Result<()> {
    let (b, _) = server().await;
    let c = b.build().await?;
    c.users().get("u").await?;
    c.users().by_username("test").await?;
    c.chats().search().send().await?;
    c.chats().count(Default::default()).await?;
    c.chats().mark_read_if_needed("c").await?;
    c.chats()
        .update(
            "c",
            UpdateChat {
                bookmarked: Field::Set(true),
                ..Default::default()
            },
        )
        .await?;
    let file = || Upload {
        name: "photo.png".into(),
        mime: "image/png".into(),
        bytes: b"abc".to_vec(),
    };
    c.messages().upload("c", file()).await?;
    c.messages().send("c", None, Some(file())).await?;
    c.messages().send("c", Some("test"), None).await?;
    c.messages().update("m", "test").await?;
    c.messages().remove("m").await?;
    c.messages()
        .send_bulk(BulkMessage {
            text: "test".into(),
            selector: None,
            buttons: None,
        })
        .await?;
    c.templates().auto_responses().send().await?;
    c.deals().count(None).await?;
    c.deals().create("i", None).await?;
    c.deals().get("d").await?;
    c.deals().update_status("d", DealStatus::Sent).await?;
    c.deals().report_problem("d", "p", "test").await?;
    c.deals().resolve_problem("d").await?;
    Ok(())
}
#[tokio::test]
async fn ordered_snapshot() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    let mut events = c.events().await?;
    assert!(matches!(c.events().await, Err(Error::AlreadyListening)));
    assert!(matches!(next(&mut events).await.event, Event::Ready));
    assert_eq!(s.count("markChatAsRead"), 0);
    assert_eq!(s.count("testimonials"), 0);
    s.phase.store(1, SeqCst);
    assert!(matches!(
        next(&mut events).await.event,
        Event::DealUpdated(_)
    ));
    assert!(matches!(next(&mut events).await.event, Event::DealPaid(_)));
    assert!(matches!(
        next(&mut events).await.event,
        Event::ChatUpdated(_)
    ));
    for expected in ["middle", "new"] {
        assert!(
            matches!(next(&mut events).await.event,Event::Message{message,..} if message.id==expected)
        )
    }
    assert!(
        tokio::time::timeout(Duration::from_millis(150), events.next())
            .await
            .is_err()
    );
    events.close().await;
    Ok(())
}
#[tokio::test]
async fn gap_and_startup() -> Result<()> {
    let (b, s) = server().await;
    let c = b.mark_read_on_start(true).build().await?;
    let mut events = c.events().await?;
    next(&mut events).await;
    s.phase.store(2, SeqCst);
    next(&mut events).await;
    assert!(matches!(next(&mut events).await.event, Event::Gap { .. }));
    assert_eq!(s.count("markChatAsRead"), 1);
    Ok(())
}
#[tokio::test]
async fn overflow_retains_baseline() -> Result<()> {
    let (b, s) = server().await;
    s.phase.store(9, SeqCst);
    let c = b.mark_read_on_start(true).snapshot_limit(1).build().await?;
    let mut events = c.events().await?;
    assert!(matches!(events.next().await, Some(Err(Error::Overflow))));
    assert_eq!(s.count("markChatAsRead"), 0);
    s.phase.store(0, SeqCst);
    assert!(matches!(next(&mut events).await.event, Event::Ready));
    Ok(())
}
#[cfg(feature = "sqlite")]
#[tokio::test]
async fn durable_delivery() -> Result<()> {
    let (b, s) = server().await;
    let dir = tempfile::tempdir().unwrap();
    let c = b
        .storage(Storage::Sqlite(dir.path().join("test.sqlite")))
        .build()
        .await?;
    let mut stream = c.events().await?;
    next(&mut stream).await;
    s.phase.store(1, SeqCst);
    let first = next(&mut stream).await;
    stream.close().await;
    let mut stream = c.events().await?;
    let mut claimed = c.claimed_events().await?;
    assert_eq!(claimed.len(), 1);
    assert_eq!(claimed[0].key, first.key);
    claimed.pop().unwrap().ack().await?;
    let paid = next(&mut stream).await;
    assert!(matches!(paid.event, Event::DealPaid(_)));
    paid.ack().await?;
    assert!(c.claimed_events().await?.is_empty());
    Ok(())
}
#[tokio::test]
async fn cookie_scope_and_session_change() -> Result<()> {
    let (b, s) = server().await;
    let file = tempfile::NamedTempFile::new().unwrap();
    std::fs::write(file.path(),"# Netscape HTTP Cookie File\n.other.com\tTRUE\t/\tTRUE\t0\ttoken\twrong\n.playerok.com\tTRUE\t/\tTRUE\t1\texpired\told\n#HttpOnly_.playerok.com\tTRUE\t/\tTRUE\t0\ttoken\ttest\n").unwrap();
    let mut client = b.cookies_file(file.path()).build().await?;
    client.account_id().await?;
    let clone = client.clone();
    assert!(client.update_credentials("token=other").is_err());
    drop(clone);
    client.reload_cookies(file.path()).await?;
    client.account_id().await?;
    assert_eq!(s.count("viewer"), 2);
    Ok(())
}

#[test]
fn nullable_participants_and_invalid_pages() {
    let valid = json!({"edges":[null,{},{"node":{"id":"chat","participants":null,"type":"SUPPORT"}}],"pageInfo":{"hasNextPage":false}});
    let parsed: Page<Chat> = serde_json::from_value(valid).unwrap();
    assert_eq!(parsed.items[0].r#type.as_deref(), Some("SUPPORT"));
    assert!(parsed.items[0].participants().is_empty());
    for invalid in [
        Value::Null,
        json!({}),
        page(vec![json!({"id":""})]),
        page(vec![json!({})]),
        json!({"edges":[],"pageInfo":null}),
    ] {
        assert!(serde_json::from_value::<Page<Chat>>(invalid).is_err());
    }
}
#[tokio::test]
async fn incomplete_pagination_is_not_a_snapshot() -> Result<()> {
    let (b, s) = server().await;
    s.phase.store(10, SeqCst);
    let c = b.mark_read_on_start(true).build().await?;
    let mut stream = c.events().await?;
    assert!(matches!(stream.next().await, Some(Err(Error::Protocol(_)))));
    assert_eq!(s.count("markChatAsRead"), 0);
    Ok(())
}

#[cfg(feature = "sqlite")]
#[tokio::test]
async fn replay_across_batches_in_memory_sqlite() -> Result<()> {
    let (b, s) = server().await;
    let c = b
        .capacity(2)
        .storage(Storage::Sqlite(":memory:".into()))
        .build()
        .await?;
    let mut stream = c.events().await?;
    next(&mut stream).await;
    s.phase.store(1, SeqCst);
    next(&mut stream).await.ack().await?;
    stream.close().await;
    let mut stream = c.events().await?;
    let mut keys = vec![];
    for _ in 0..4 {
        let d = next(&mut stream).await;
        keys.push(d.key.clone());
        d.ack().await?;
    }
    assert_eq!(
        keys,
        ["paid:d", "event:2", "message:c:middle", "message:c:new"]
    );
    assert!(matches!(next(&mut stream).await.event, Event::Ready));
    Ok(())
}

impl Mock {
    fn last(&self) -> Value {
        self.calls.lock().unwrap().last().unwrap().1.clone()
    }
}
fn images() -> Vec<Upload> {
    (0..2)
        .map(|i| Upload {
            name: format!("{i}.png"),
            mime: "image/png".into(),
            bytes: format!("image-{i}").into_bytes(),
        })
        .collect()
}
fn draft() -> CreateItem {
    CreateItem {
        game_category_id: "category".into(),
        name: "test".into(),
        price: "123.123456789012345678".parse().unwrap(),
        ..Default::default()
    }
}

#[tokio::test]
async fn item_filters_and_catalog() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    let filter = ItemFilter {
        user_id: Field::Set("other".into()),
        category_id: Field::Null,
        with_official: Field::Set(false),
        ..Default::default()
    };
    let items = c.items().list().filter(filter.clone()).send().await?;
    assert_eq!(
        items.items[0].game.as_ref().unwrap().name.as_deref(),
        Some("game")
    );
    assert_eq!(
        s.last()["filter"],
        json!({"userId":"other","categoryId":null,"withOfficial":false})
    );
    assert_eq!(s.count("viewer"), 0);
    c.items().mine().filter(filter).send().await?;
    assert_eq!(s.last()["filter"]["userId"], "u");
    c.items().by_slug("slug").await?;
    assert_eq!(
        s.last(),
        json!({"slug":"slug","showForbiddenImage":true,"hasSupportAccess":false})
    );
    c.items().get("i").await?;
    let priorities = c.items().priorities("i", draft().price).await?;
    assert_eq!(priorities[0].id, "priority");
    assert_eq!(s.last()["price"].to_string(), "123.123456789012345678");
    let catalog = c.catalog();
    let games = catalog
        .games()
        .filter(GameFilter {
            name: Field::Set("demo".into()),
        })
        .send()
        .await?;
    assert_eq!(
        games.items[0].categories.as_ref().unwrap()[0].id,
        "category"
    );
    assert_eq!(catalog.game("game").await?.unwrap().id, "game");
    catalog.game_by_slug("abc").await?;
    assert_eq!(s.last(), json!({"slug":"abc"}));
    catalog.category("category").await?;
    catalog.category_by_slug("slug").await?;
    catalog.obtaining_types("category").send().await?;
    catalog
        .data_fields("category")
        .obtaining_type("type")
        .send()
        .await?;
    assert_eq!(
        s.last()["filter"],
        json!({"gameCategoryId":"category","obtainingTypeId":"type"})
    );
    Ok(())
}
#[tokio::test]
async fn item_attachments_and_exact_price() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    c.items().create(draft(), images()).await?;
    assert_eq!(
        s.last()["input"]["price"].to_string(),
        "123.123456789012345678"
    );
    let changes = UpdateItem {
        comment: Field::Null,
        price: Field::Set(draft().price),
        ..Default::default()
    };
    c.items().update("i", &changes, images()).await?;
    let vars = s.last();
    assert_eq!(vars["input"]["price"].to_string(), "123.123456789012345678");
    assert_eq!(vars["input"].get("comment"), Some(&Value::Null));
    assert!(vars["input"].get("name").is_none());
    c.items().publish("i", &PublishItem::default()).await?;
    assert_eq!(s.last()["input"], json!({"id":"i","providerId":"LOCAL"}));
    Ok(())
}
#[tokio::test]
async fn batch_and_partial_workflows() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    let options = PublishItem::default();
    let raise = PublishItem {
        priority_status_id: Some("p".into()),
        ..Default::default()
    };
    c.workflows()
        .publish_and_raise_item("i", &options, &raise)
        .await?;
    assert_eq!(s.last()["input"]["priorityStatusId"], "p");
    c.items().publish_many(&["x", "y"], &options).await?;
    c.items()
        .update_many(
            &["x", "y"],
            &UpdateItem {
                description: Field::Set("test".into()),
                ..Default::default()
            },
        )
        .await?;
    s.phase.store(14, SeqCst);
    let results = c.items().remove_many(&["a", "bad", "c"]).await?;
    assert!(results[0].result.is_ok() && results[2].result.is_ok());
    assert!(matches!(
        results[1].result,
        Err(Error::UnknownMutationResult("removeItem"))
    ));
    assert_eq!(s.count("removeItem"), 3);
    let steps = c
        .workflows()
        .create_and_publish_item(draft(), images(), &options)
        .await?;
    assert_eq!(steps[0].result.as_ref().unwrap().id, "ok");
    assert!(matches!(
        steps[1].result,
        Err(Error::UnknownMutationResult("publishItem"))
    ));
    assert_eq!(s.count("createItem"), 1);
    assert_eq!(s.count("publishItem"), 4);
    Ok(())
}
#[tokio::test]
async fn invalid_marketplace_inputs_send_nothing() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    let mut invalid = draft();
    invalid.price = Decimal::NEGATIVE_ONE;
    assert!(c.items().create(invalid, images()).await.is_err());
    assert!(c.items().create(draft(), vec![]).await.is_err());
    assert!(c.items().remove_many(&["a", "a"]).await.is_err());
    assert!(c.items().remove_many(&["a", ""]).await.is_err());
    assert!(
        c.workflows()
            .publish_and_raise_item("i", &Default::default(), &Default::default())
            .await
            .is_err()
    );
    assert!(c.reviews().create("deal", 0, "").await.is_err());
    assert!(
        c.reviews()
            .update(
                "r",
                UpdateReview {
                    rating: Field::Set(6),
                    ..Default::default()
                }
            )
            .await
            .is_err()
    );
    assert!(c.catalog().data_fields("").send().await.is_err());
    assert!(s.calls.lock().unwrap().is_empty());
    Ok(())
}
#[tokio::test]
async fn reviews_crud_and_ownership() -> Result<()> {
    let (b, s) = server().await;
    let c = b.build().await?;
    c.reviews()
        .list()
        .filter(UserFilter {
            user_id: Field::Null,
        })
        .send()
        .await?;
    assert_eq!(s.last()["filter"], json!({"userId":null}));
    c.reviews().list().send().await?;
    assert_eq!(s.last()["filter"]["userId"], "u");
    c.reviews().create("deal", 5, "great").await?;
    assert_eq!(
        s.last()["input"],
        json!({"dealId":"deal","rating":5,"text":"great"})
    );
    c.reviews()
        .update(
            "r",
            UpdateReview {
                text: Field::Null,
                ..Default::default()
            },
        )
        .await?;
    assert_eq!(s.last()["input"], json!({"id":"r","text":null}));
    c.reviews().remove("r").await?;
    assert_eq!(s.last(), json!({"id":"r","showForbiddenImage":true}));
    Ok(())
}
#[tokio::test]
async fn optional_review_failure_preserves_baseline() -> Result<()> {
    let (b, s) = server().await;
    let c = b.include_reviews(true).attempts(1).build().await?;
    let mut stream = c.events().await?;
    assert!(matches!(next(&mut stream).await.event, Event::Ready));
    s.phase.store(11, SeqCst);
    assert!(matches!(
        next(&mut stream).await.event,
        Event::ReviewsUnavailable
    ));
    s.phase.store(12, SeqCst);
    assert!(
        matches!(next(&mut stream).await.event,Event::ReviewUpdated(review) if review.rating==Some(5))
    );
    s.phase.store(13, SeqCst);
    assert!(
        matches!(next(&mut stream).await.event,Event::ReviewCreated(review) if review.id=="second")
    );
    Ok(())
}

#[cfg(feature = "sqlite")]
#[tokio::test]
async fn v01_checkpoint_seeds_reviews_and_resumes_after_restart() -> Result<()> {
    let (b, s) = server().await;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("v01.sqlite");
    let checkpoint = json!({
        "initialized":true,
        "chats":{"c":{"last":"old","unread":1}},
        "deals":{"d":{"status":"UNKNOWN_STATUS","problem":null}},
        "recent":[],"versions":{},"sequence":7
    });
    let db = rusqlite::Connection::open(&path).unwrap();
    db.execute_batch("CREATE TABLE sdk_snapshots(account TEXT PRIMARY KEY, state TEXT NOT NULL)")
        .unwrap();
    db.execute(
        "INSERT INTO sdk_snapshots VALUES('u',?)",
        [checkpoint.to_string()],
    )
    .unwrap();
    drop(db);
    let c = b
        .include_reviews(true)
        .storage(Storage::Sqlite(path))
        .build()
        .await?;
    let mut stream = c.events().await?;
    assert!(matches!(next(&mut stream).await.event, Event::Ready));
    stream.close().await;
    s.phase.store(12, SeqCst);
    let mut stream = c.events().await?;
    let event = next(&mut stream).await;
    assert_eq!(event.key, "event:8");
    assert!(matches!(&event.event,Event::ReviewUpdated(review) if review.rating==Some(5)));
    event.ack().await?;
    assert!(matches!(next(&mut stream).await.event, Event::Ready));
    Ok(())
}

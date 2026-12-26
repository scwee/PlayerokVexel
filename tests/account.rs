//! All session codes, cookies and payment responses here are synthetic.
use axum::{
    Json, Router,
    body::Bytes,
    extract::{Query, State},
    http::{HeaderMap, StatusCode, header::SET_COOKIE},
    response::{IntoResponse, Response},
    routing::any,
};
use playerok_sdk::*;
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::Duration,
};

const EMAIL: &str = "tester@example.invalid";
#[derive(Default)]
struct Fixture {
    calls: Mutex<Vec<(String, Value)>>,
    mode: &'static str,
}
impl Fixture {
    fn count(&self, name: &str) -> usize {
        self.calls
            .lock()
            .unwrap()
            .iter()
            .filter(|(op, _)| op == name)
            .count()
    }
    fn last(&self) -> Value {
        self.calls.lock().unwrap().last().unwrap().1.clone()
    }
}
fn page(node: Value) -> Value {
    json!({"edges":[{"node":node}],"pageInfo":{"hasNextPage":false}})
}
async fn handler(
    State(s): State<Arc<Fixture>>,
    headers: HeaderMap,
    Query(params): Query<HashMap<String, String>>,
    body: Bytes,
) -> Response {
    let op = headers["x-gql-op"].to_str().unwrap();
    let vars: Value = if let Some(raw) = params.get("variables") {
        serde_json::from_str(raw).unwrap()
    } else {
        let payload: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(payload["operationName"], op);
        assert!(payload["query"].as_str().unwrap().starts_with("mutation"));
        payload["variables"].clone()
    };
    s.calls.lock().unwrap().push((op.to_owned(), vars.clone()));
    if matches!(op, "getEmailAuthCode" | "checkEmailAuthCode") {
        assert!(!headers.contains_key("cookie"))
    } else {
        assert_eq!(headers["cookie"], "token=synthetic")
    }
    if s.mode == "unavailable" {
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    }
    if s.mode == "rejected" {
        return Json(json!({"errors":[{"message":"private","extensions":{"code":"private"}}]}))
            .into_response();
    }
    if s.mode == "disconnect" {
        let interrupted = futures_util::stream::iter([
            Ok(Bytes::from_static(b"{")),
            Err(std::io::Error::from(std::io::ErrorKind::ConnectionReset)),
        ]);
        return Response::new(axum::body::Body::from_stream(interrupted));
    }
    let value = match op {
        "getEmailAuthCode" => {
            assert_eq!(vars, json!({"email":EMAIL}));
            json!(true)
        }
        "checkEmailAuthCode" => {
            assert_eq!(vars, json!({"input":{"email":EMAIL,"code":"001234"}}));
            let mut r = Json(json!({"data":{"checkEmailAuthCode":{"id":"a"}}})).into_response();
            for cookie in [
                "other=one",
                match s.mode {
                    "missing" => "x=token=synthetic",
                    "expired" => "token=synthetic; Max-Age=0",
                    "date" => "token=synthetic; Expires=Wed, 21 Oct 2015 07:28:00 GMT",
                    "domain" => "token=synthetic; Domain=other.invalid",
                    "path" => "token=synthetic; Path=/unrelated",
                    _ => "token=synthetic; Domain=.playerok.com; Path=/; Secure; HttpOnly",
                },
                "other=two",
            ] {
                r.headers_mut().append(SET_COOKIE, cookie.parse().unwrap());
            }
            return r;
        }
        "viewer" if s.mode == "mismatch" => json!({"id":"b"}),
        "viewer" => json!({"id":"a"}),
        "logOut" if s.mode == "malformed" => json!({}),
        "logOut" => json!({"status":"ok","statusCode":200}),
        "transactions" => {
            page(json!({"id":"t","value":"1.23","fee":0.12,"status":"FUTURE_STATUS"}))
        }
        "transaction" if vars["id"] == "missing" => Value::Null,
        "transaction" | "requestWithdrawal" => json!({"id":"t","value":12.5}),
        "verifiedCards" => {
            page(json!({"id":"c","cardFirstSix":"123456","cardLastFour":"0099","isChosen":true}))
        }
        "payouts" => page(json!({"id":"p","to":"hidden","status":"OK","value":"1.23"})),
        "createPayout" => json!({"id":"p"}),
        "createPaymentURL" if s.mode == "malformed" => json!("http://example.invalid/unsafe"),
        "createPaymentURL" => json!("https://example.invalid/test"),
        "setChosenCard" if s.mode == "malformed" => json!("true"),
        "setChosenCard" => json!(false),
        _ => panic!("unexpected operation"),
    };
    Json(json!({"data":{(op):value}})).into_response()
}
async fn server(mode: &'static str) -> (ClientBuilder, Arc<Fixture>) {
    let state = Arc::new(Fixture {
        mode,
        ..Default::default()
    });
    let router = Router::new()
        .route("/graphql", any(handler))
        .with_state(state.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    (
        Client::builder()
            .local_endpoint(address)
            .request_spacing(Duration::ZERO),
        state,
    )
}

#[tokio::test]
async fn login_confirmation_and_logout() -> Result<()> {
    let (b, s) = server("ok").await;
    let pending = b.request_email_code(&format!(" {EMAIL} ")).await?;
    assert_eq!(s.count("checkEmailAuthCode"), 0);
    let mut c = pending.verify(" 001234 ").await?;
    assert_eq!(c.account_id().await?, "a");
    assert_eq!(s.count("viewer"), 1);
    let clone = c.clone();
    assert!(matches!(c.logout().await, Err(Error::Invalid(_))));
    assert_eq!(s.count("logOut"), 0);
    drop(clone);
    c.logout().await?;
    assert_eq!(s.count("logOut"), 1);
    assert!(matches!(c.account_id().await, Err(Error::Authentication)));
    assert!(matches!(
        c.finance().cards().send().await,
        Err(Error::Authentication)
    ));
    assert_eq!(s.count("viewer"), 1);
    assert_eq!(s.count("verifiedCards"), 0);
    c.update_credentials("token=synthetic")?;
    c.account_id().await?;
    assert_eq!(s.count("viewer"), 2);
    Ok(())
}
#[tokio::test]
async fn callback_and_standalone_verification() -> Result<()> {
    let (b, s) = server("ok").await;
    b.login_with_email(EMAIL, || async { Ok("001234".into()) })
        .await?;
    assert_eq!(s.count("getEmailAuthCode"), 1);
    let (b, s) = server("ok").await;
    b.login_with_email_code(EMAIL, "001234").await?;
    assert_eq!(s.count("getEmailAuthCode"), 0);
    assert_eq!(s.count("checkEmailAuthCode"), 1);
    Ok(())
}
#[tokio::test]
async fn login_requires_valid_cookie_and_matching_viewer() {
    for mode in [
        "missing", "expired", "date", "domain", "path", "mismatch", "rejected",
    ] {
        let (b, s) = server(mode).await;
        assert!(
            matches!(
                b.login_with_email_code(EMAIL, "001234").await,
                Err(Error::Authentication)
            ),
            "{mode}"
        );
        assert_eq!(s.count("viewer"), usize::from(mode == "mismatch"));
    }
}
#[tokio::test]
async fn invalid_input_and_rejected_email() {
    let (b, s) = server("ok").await;
    assert!(b.request_email_code("not-an-email").await.is_err());
    assert_eq!(s.count("getEmailAuthCode"), 0);
    let (b, s) = server("ok").await;
    assert!(b.login_with_email_code(EMAIL, " ").await.is_err());
    assert_eq!(s.count("checkEmailAuthCode"), 0);
    let (b, s) = server("rejected").await;
    let result = b
        .login_with_email(EMAIL, || async {
            panic!("prompted after rejected request")
        })
        .await;
    assert!(matches!(result, Err(Error::Authentication)));
    assert_eq!(s.count("getEmailAuthCode"), 1);
    let (b, s) = server("ok").await;
    assert!(
        b.token("synthetic")
            .request_email_code(EMAIL)
            .await
            .is_err()
    );
    assert_eq!(s.count("getEmailAuthCode"), 0);
}
#[tokio::test]
async fn finance_pagination_and_redaction() -> Result<()> {
    let (b, s) = server("ok").await;
    let c = b.token("synthetic").build().await?;
    let f = c.finance();
    let cards = f.cards().send().await?;
    let card = &cards.items[0];
    assert_eq!(card.card_last_four.as_deref(), Some("0099"));
    assert_eq!(card.is_chosen, Some(true));
    assert!(!format!("{card:?}").contains("0099"));
    assert_eq!(s.count("viewer"), 0);
    let filter = FinanceFilter {
        user_id: Field::Null,
        operation: Field::Set("TEST".into()),
        ..Default::default()
    };
    f.transactions().filter(filter).first(3).send().await?;
    assert_eq!(
        s.last(),
        json!({"filter":{"userId":null,"operation":"TEST"},"pagination":{"first":3},"hasSupportAccess":false})
    );
    let tx = f.transactions().send().await?.items.remove(0);
    assert_eq!(tx.fee, Some(Decimal::new(12, 2)));
    assert_eq!(tx.status.as_deref(), Some("FUTURE_STATUS"));
    assert_eq!(s.last()["filter"]["userId"], "a");
    let payout = f.payouts().send().await?.items.remove(0);
    assert!(!format!("{payout:?}").contains("hidden"));
    assert_eq!(s.last()["filter"]["userId"], "a");
    assert_eq!(s.count("viewer"), 1);
    assert!(f.transaction("missing").await?.is_none());
    assert_eq!(f.transaction("t").await?.unwrap().id, "t");
    Ok(())
}
fn payment() -> Payment {
    Payment::new("10.123456789012345678".parse().unwrap(), "test")
}
#[tokio::test]
async fn financial_mutation_contracts() -> Result<()> {
    let (b, s) = server("ok").await;
    let c = b.token("synthetic").build().await?;
    let f = c.finance();
    let mut p = payment();
    p.fields.insert("extra".into(), json!(false));
    f.withdraw(p).await?;
    let input = &s.last()["input"];
    assert_eq!(input["value"].to_string(), "10.123456789012345678");
    assert_eq!(input["providerId"], "test");
    assert_eq!(input["extra"], false);
    assert_eq!(
        f.payment_url(payment()).await?,
        "https://example.invalid/test"
    );
    let fields = ProviderInput::from_iter([("custom".into(), json!("x"))]);
    f.create_payout(fields).await?;
    assert_eq!(s.last(), json!({"input":{"custom":"x"}}));
    assert!(!f.choose_card("card").await?);
    assert_eq!(s.last(), json!({"input":{"id":"card"}}));
    Ok(())
}
#[tokio::test]
async fn payment_validation_precedes_network() -> Result<()> {
    let (b, s) = server("ok").await;
    let c = b.token("synthetic").build().await?;
    for key in ["value", "providerId"] {
        let mut p = payment();
        p.fields.insert(key.into(), json!(1));
        assert!(c.finance().withdraw(p).await.is_err());
    }
    for value in [Decimal::ZERO, Decimal::NEGATIVE_ONE] {
        assert!(
            c.finance()
                .payment_url(Payment::new(value, "p"))
                .await
                .is_err()
        );
    }
    assert!(
        c.finance()
            .withdraw(Payment::new(Decimal::ONE, ""))
            .await
            .is_err()
    );
    assert!(c.finance().choose_card("").await.is_err());
    assert!(s.calls.lock().unwrap().is_empty());
    Ok(())
}
#[tokio::test]
async fn uncertain_writes_are_not_repeated() -> Result<()> {
    for mode in ["disconnect", "unavailable"] {
        let (b, s) = server(mode).await;
        let c = b.token("synthetic").build().await?;
        assert!(matches!(
            c.finance().withdraw(payment()).await,
            Err(Error::UnknownMutationResult("requestWithdrawal"))
        ));
        assert_eq!(s.count("requestWithdrawal"), 1);
        let (b, s) = server(mode).await;
        assert!(matches!(
            b.request_email_code(EMAIL).await,
            Err(Error::UnknownMutationResult("getEmailAuthCode"))
        ));
        assert_eq!(s.count("getEmailAuthCode"), 1);
    }
    Ok(())
}
#[tokio::test]
async fn malformed_mutation_receipts_are_uncertain() -> Result<()> {
    let (b, s) = server("malformed").await;
    let mut c = b.token("synthetic").build().await?;
    assert!(matches!(
        c.finance().payment_url(payment()).await,
        Err(Error::UnknownMutationResult("createPaymentURL"))
    ));
    assert!(matches!(
        c.finance().choose_card("c").await,
        Err(Error::UnknownMutationResult("setChosenCard"))
    ));
    assert!(matches!(
        c.logout().await,
        Err(Error::UnknownMutationResult("logOut"))
    ));
    assert_eq!(s.count("logOut"), 1);
    Ok(())
}

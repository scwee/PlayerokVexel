use crate::*;
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json, value::RawValue};
use std::{collections::HashMap, time::Duration};
use tokio::time::{Instant, sleep, sleep_until, timeout};

#[derive(Deserialize)]
struct Envelope<'a> {
    #[serde(borrow)]
    data: Option<HashMap<String, &'a RawValue>>,
    errors: Option<Vec<Value>>,
}
fn decode<T: DeserializeOwned>(
    bytes: &[u8],
    name: &'static str,
    root: &str,
    write: bool,
) -> Result<T> {
    let invalid = || {
        if write {
            Error::UnknownMutationResult(name)
        } else {
            Error::Protocol(name)
        }
    };
    let env: Envelope = serde_json::from_slice(bytes).map_err(|_| invalid())?;
    if let Some(e) = env.errors.as_ref().and_then(|v| v.first()) {
        if write && env.data.is_some() {
            return Err(invalid());
        }
        return Err(
            match e["extensions"]["code"].as_str().unwrap_or("UNKNOWN") {
                "UNAUTHENTICATED" => Error::Authentication,
                "FORBIDDEN" => Error::Forbidden,
                c => Error::Graphql(c.to_owned()),
            },
        );
    }
    let raw = env
        .data
        .as_ref()
        .and_then(|d| d.get(root))
        .ok_or_else(invalid)?;
    serde_json::from_str(raw.get()).map_err(|_| invalid())
}
impl Client {
    pub(crate) async fn request<T: DeserializeOwned>(
        &self,
        name: &'static str,
        vars: Value,
        file: Option<Upload>,
    ) -> Result<T> {
        self.request_files(name, vars, file.into_iter().collect())
            .await
    }

    pub(crate) async fn request_files<T: DeserializeOwned>(
        &self,
        name: &'static str,
        vars: Value,
        files: Vec<Upload>,
    ) -> Result<T> {
        let _session = self.session_request().await?;
        self.execute(name, vars, files, None, None).await
    }

    pub(crate) async fn execute<T: DeserializeOwned>(
        &self,
        name: &'static str,
        mut vars: Value,
        mut files: Vec<Upload>,
        mut session: Option<&mut Option<reqwest::header::HeaderValue>>,
        mut probe: Option<&mut SessionChange>,
    ) -> Result<T> {
        let login = matches!(name, "getEmailAuthCode" | "checkEmailAuthCode");
        if self.0.cookies.header().is_empty() && !login {
            return Err(Error::Authentication);
        }
        let (query, hash) = operation(name);
        let root = match name {
            "userChats" => "chats",
            "GamePage" => "game",
            "GamePageCategory" => "gameCategory",
            "viewerBalance" | "viewerHasEnabledNotifications" => "viewer",
            _ => name,
        };
        let write = query.starts_with("mutation");
        let config = &self.0.config;
        let _guard = if write {
            Some(self.0.writes.lock().await)
        } else {
            None
        };
        for (key, value) in [("hasSupportAccess", false), ("showForbiddenImage", true)] {
            if query.lines().next().unwrap().contains(&format!("${key}:")) {
                vars[key] = json!(value);
            }
        }
        let mut payload = json!({"operationName":name,"variables":vars});
        if !write {
            payload["extensions"] = json!({"persistedQuery":{"version":1,"sha256Hash":hash}})
        }
        let mut full = write;
        let mut attempt = 0;
        let mut sent = false;
        let outcome = timeout(config.timeout, async {
            loop {
                {
                    let mut next = self.0.next.lock().await;
                    sleep_until(*next).await;
                    *next = Instant::now() + config.spacing;
                }
                tracing::debug!(operation = name, attempt, "GraphQL request");
                let url = &self.0.endpoint;
                let req = if full {
                    payload["query"] = json!(query);
                    let r = self.0.http.post(url);
                    if !files.is_empty() {
                        r.multipart(multipart(name, &payload, std::mem::take(&mut files))?)
                    } else {
                        r.json(&payload)
                    }
                } else {
                    self.0.http.get(url).query(&[
                        ("operationName", name),
                        ("variables", &vars.to_string()),
                        ("extensions", &payload["extensions"].to_string()),
                    ])
                };
                let cookie = match probe.as_deref() {
                    Some(delta) => delta.apply(&self.0.cookies.header())?,
                    None if sent && !write => self.0.cookies.retry_header()?,
                    None => self.0.cookies.header(),
                };
                let req = if login {
                    req
                } else {
                    req.header("cookie", cookie.clone())
                };
                let req = req
                    .header("accept", "application/json")
                    .header("origin", "https://playerok.com")
                    .header("referer", "https://playerok.com/")
                    .header("x-gql-op", name)
                    .header("x-apollo-operation-name", name)
                    .header("x-gql-path", "/")
                    .header("x-timezone-offset", "0");
                sent = true;
                let response = async {
                    let r = req.send().await.map_err(|_| Error::Transport)?;
                    match r.status().as_u16() {
                        401 => Err(Error::Authentication),
                        403 => Err(Error::Forbidden),
                        429 => {
                            if let Some(delay) = r
                                .headers()
                                .get("retry-after")
                                .and_then(|h| h.to_str().ok())
                                .and_then(|s| s.parse::<u32>().ok())
                            {
                                let mut next = self.0.next.lock().await;
                                *next =
                                    (*next).max(Instant::now() + Duration::from_secs(delay.into()));
                            }
                            Err(Error::RateLimited)
                        }
                        status => {
                            if status == 200
                                && let Some(slot) = session.as_deref_mut()
                            {
                                *slot = crate::auth::session_cookie(r.headers());
                            }
                            let updates = (self.0.cookies.track
                                && !login
                                && name != "logOut"
                                && r.headers().contains_key(reqwest::header::SET_COOKIE))
                            .then(|| r.headers().clone());
                            let bytes = r.bytes().await.map_err(|_| Error::Transport)?;
                            let result = match status {
                                // Playerok can return an APQ cache miss with HTTP 500.
                                // Only this explicit query error permits a full document retry.
                                500 if !write && !full => {
                                    match decode::<()>(&bytes, name, root, false) {
                                        Err(Error::Graphql(code))
                                            if code == "PERSISTED_QUERY_NOT_FOUND" =>
                                        {
                                            Err(Error::Graphql(code))
                                        }
                                        _ => Err(Error::Http(500)),
                                    }
                                }
                                200 => decode(&bytes, name, root, write),
                                400 if !write => match decode(&bytes, name, root, false) {
                                    Ok(()) => Err(Error::Http(400)),
                                    Err(e) => Err(e),
                                },
                                _ => Err(Error::Http(status)),
                            };
                            let apq_miss = !write
                                && !full
                                && matches!(&result,
                                Err(Error::Graphql(code)) if code == "PERSISTED_QUERY_NOT_FOUND");
                            if (result.is_ok() || apq_miss)
                                && let Some(headers) = updates
                            {
                                if let Some(delta) = probe.as_deref_mut() {
                                    delta.observe(&headers);
                                } else {
                                    self.0.cookies.observe(&headers);
                                }
                            }
                            result
                        }
                    }
                }
                .await;
                match response {
                    Err(Error::Graphql(_)) if login => return Err(Error::Authentication),
                    Err(Error::Graphql(ref c)) if !full && c == "PERSISTED_QUERY_NOT_FOUND" => {
                        full = true;
                    }
                    Err(Error::Transport | Error::RateLimited | Error::Http(_)) if write => {
                        return Err(Error::UnknownMutationResult(name));
                    }
                    Err(Error::Transport | Error::RateLimited | Error::Http(500..=599))
                        if attempt + 1 < config.attempts =>
                    {
                        sleep(Duration::from_millis(200 << attempt.min(5))).await;
                        attempt += 1;
                    }
                    other => return other,
                }
            }
        })
        .await;
        outcome.unwrap_or_else(|_| {
            Err(if write && sent {
                Error::UnknownMutationResult(name)
            } else {
                Error::Transport
            })
        })
    }
}

fn multipart(name: &str, payload: &Value, files: Vec<Upload>) -> Result<reqwest::multipart::Form> {
    use reqwest::multipart::{Form, Part};
    let mut map = json!({});
    for i in 0..files.len() {
        let path = match name {
            "createItem" => format!("variables.attachments.{i}"),
            "updateItem" => format!("variables.addedAttachments.{i}"),
            _ => "variables.file".to_owned(),
        };
        map[i.to_string()] = json!([path]);
    }
    let mut form = Form::new()
        .text("operations", payload.to_string())
        .text("map", map.to_string());
    for (i, file) in files.into_iter().enumerate() {
        let part = Part::bytes(file.bytes)
            .file_name(file.name)
            .mime_str(&file.mime)
            .map_err(|_| Error::Invalid("mime"))?;
        form = form.part(i.to_string(), part);
    }
    Ok(form)
}

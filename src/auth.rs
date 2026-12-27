use crate::*;
use reqwest::header::{HeaderMap, HeaderValue, SET_COOKIE};
use serde::Deserialize;
use serde_json::json;
use std::{sync::Arc, time::SystemTime};

/// A single email challenge. The email and session never appear in Debug output.
#[must_use = "call verify with the code received by email"]
pub struct EmailLogin {
    client: Client,
    email: String,
}

fn validate_email(email: &str) -> Result<&str> {
    let email = email.trim();
    let (local, domain) = email.split_once('@').ok_or(Error::Invalid("email"))?;
    if local.is_empty()
        || domain.contains('@')
        || !domain.contains('.')
        || domain.split('.').any(str::is_empty)
        || email.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err(Error::Invalid("email"));
    }
    Ok(email)
}

impl ClientBuilder {
    async fn challenge(self, email: &str) -> Result<EmailLogin> {
        let email = validate_email(email)?.to_owned();
        Ok(EmailLogin {
            client: self.email_client().await?,
            email,
        })
    }
    /// Sends one email. The verification step never requests a second code.
    pub async fn request_email_code(self, email: &str) -> Result<EmailLogin> {
        let pending = self.challenge(email).await?;
        let sent: serde_json::Value = pending
            .client
            .request("getEmailAuthCode", json!({"email":pending.email}), None)
            .await?;
        if sent.is_null() || sent == false {
            return Err(Error::Authentication);
        }
        Ok(pending)
    }
    /// Verify a code already requested in a previous step or process.
    pub async fn login_with_email_code(self, email: &str, code: &str) -> Result<Client> {
        self.challenge(email).await?.verify(code).await
    }
    /// Call the application-provided prompt once, only after the email request succeeds.
    pub async fn login_with_email<F, Fut>(self, email: &str, read_code: F) -> Result<Client>
    where
        F: FnOnce() -> Fut,
        Fut: Future<Output = Result<String>>,
    {
        let pending = self.request_email_code(email).await?;
        pending.verify(&read_code().await?).await
    }
}

impl EmailLogin {
    pub async fn verify(mut self, code: &str) -> Result<Client> {
        let code = code.trim();
        if code.is_empty() || code.chars().any(char::is_control) {
            return Err(Error::Invalid("email code"));
        }
        let mut token = None;
        let input = json!({"email":self.email,"code":code});
        let viewer: Profile = self
            .client
            .execute(
                "checkEmailAuthCode",
                json!({"input":input}),
                vec![],
                Some(&mut token),
                None,
            )
            .await?;
        self.client.replace(token.ok_or(Error::Authentication)?)?;
        if self.client.account_id().await? != viewer.id {
            return Err(Error::Authentication);
        }
        Ok(self.client)
    }
}

// Read only the token cookie from the login response. Do not copy unrelated
// cookies or headers, including from earlier requests, into a new account.
pub(crate) fn session_cookie(headers: &HeaderMap) -> Option<HeaderValue> {
    let mut result = None;
    for header in headers.get_all(SET_COOKIE) {
        let Ok(line) = header.to_str() else { continue };
        let mut parts = line.split(';').map(str::trim);
        let Some(token) = parts.next().and_then(|s| s.strip_prefix("token=")) else {
            continue;
        };
        result = None;
        if token.is_empty()
            || token
                .bytes()
                .any(|b| b.is_ascii_whitespace() || matches!(b, b',' | b'"' | b'\\'))
        {
            continue;
        }
        let mut valid = true;
        let mut max_age = None;
        let mut expired = false;
        for attribute in parts {
            let Some((key, value)) = attribute.split_once('=') else {
                continue;
            };
            match key.trim().to_ascii_lowercase().as_str() {
                "domain" => {
                    valid &= value
                        .trim_start_matches('.')
                        .eq_ignore_ascii_case("playerok.com")
                }
                "path" => valid &= matches!(value, "/" | "/graphql"),
                "max-age" => max_age = value.parse::<i64>().ok(),
                "expires" => {
                    expired = httpdate::parse_http_date(value).is_ok_and(|t| t <= SystemTime::now())
                }
                _ => {}
            }
        }
        if valid && max_age.map_or(!expired, |age| age > 0) {
            let mut cookie = HeaderValue::from_str(&format!("token={token}")).ok()?;
            cookie.set_sensitive(true);
            result = Some(cookie);
        }
    }
    result
}

#[derive(Deserialize)]
struct LogoutReceipt {
    #[serde(rename = "statusCode")]
    status_code: u16,
}
impl Client {
    /// Revoke this session on Playerok. Local cookie files are never modified.
    pub async fn logout(&mut self) -> Result<()> {
        if Arc::get_mut(&mut self.0).is_none() {
            return Err(Error::Invalid(
                "drop clones and event streams before logout",
            ));
        }
        let receipt: LogoutReceipt = self.request("logOut", json!({}), None).await?;
        if !(200..300).contains(&receipt.status_code) {
            return Err(Error::UnknownMutationResult("logOut"));
        }
        self.replace(HeaderValue::from_static(""))
    }
}

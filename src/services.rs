use crate::*;
use futures_util::Stream;
use serde::de::DeserializeOwned;
use serde_json::{Value, json};
use std::{collections::HashSet, marker::PhantomData};
fn id(s: &str) -> Result<&str> {
    if s.trim().is_empty() {
        Err(Error::Invalid("empty identifier"))
    } else {
        Ok(s)
    }
}
macro_rules! service {
    ($name:ident,$method:ident) => {
        pub struct $name<'a>(&'a Client);
        impl Client {
            pub fn $method(&self) -> $name<'_> {
                $name(self)
            }
        }
    };
}
macro_rules! filter {
    ($model:ty,$input:ty) => {
        impl List<'_, $model> {
            pub fn filter(mut self, filter: $input) -> Self {
                self.filter = json!(filter);
                self
            }
        }
    };
}
mod finance;
pub use finance::Finance;
mod marketplace;
pub use marketplace::*;
service!(Profiles, profile);
service!(Users, users);
service!(Chats, chats);
service!(Messages, messages);
service!(Deals, deals);
service!(Templates, templates);
impl Profiles<'_> {
    pub async fn get(&self) -> Result<Profile> {
        let profile = self
            .0
            .request::<Option<Profile>>("viewer", json!({}), None)
            .await?
            .ok_or(Error::Authentication)?;
        if self.0.0.cookies.track {
            let identity = &self.0.0.identity;
            if identity.get().is_some_and(|id| id != &profile.id) {
                return Err(Error::Authentication);
            }
            // The first viewer also binds a one-shot login preview.
            let _ = identity.set(profile.id.clone());
        }
        Ok(profile)
    }
    pub async fn balance(&self) -> Result<Option<Balance>> {
        #[derive(serde::Deserialize)]
        struct Viewer {
            balance: Option<Balance>,
        }
        Ok(self
            .0
            .request::<Option<Viewer>>("viewerBalance", json!({}), None)
            .await?
            .and_then(|v| v.balance))
    }
    pub async fn notifications_enabled(&self) -> Result<bool> {
        #[derive(serde::Deserialize)]
        struct Viewer {
            #[serde(rename = "hasEnabledNotifications")]
            enabled: bool,
        }
        Ok(self
            .0
            .request::<Viewer>("viewerHasEnabledNotifications", json!({}), None)
            .await?
            .enabled)
    }
}
impl Users<'_> {
    pub async fn get(&self, v: &str) -> Result<Option<User>> {
        self.0.request("user", json!({"id":id(v)?}), None).await
    }
    pub async fn by_username(&self, v: &str) -> Result<Option<User>> {
        self.0
            .request("user", json!({"username":id(v)?}), None)
            .await
    }
}
pub struct List<'a, T> {
    client: &'a Client,
    op: &'static str,
    filter: Value,
    first: usize,
    after: Option<String>,
    mine: bool,
    marker: PhantomData<T>,
}
impl<'a, T: DeserializeOwned + 'a> List<'a, T> {
    fn new(client: &'a Client, op: &'static str, filter: Value) -> Self {
        Self {
            client,
            op,
            filter,
            first: 20,
            after: None,
            mine: false,
            marker: PhantomData,
        }
    }
    pub fn first(mut self, n: usize) -> Self {
        self.first = n;
        self
    }
    pub fn after(mut self, c: impl Into<String>) -> Self {
        self.after = Some(c.into());
        self
    }
    async fn fetch(&self, n: usize) -> Result<Page<T>> {
        if !(1..=100).contains(&self.first) {
            return Err(Error::Invalid("first must be 1..100"));
        }
        if self.op == "chatMessages" {
            id(self.filter["chatId"].as_str().unwrap_or_default())?;
        }
        let mut filter = self.filter.clone();
        if matches!(
            self.op,
            "gameCategoryDataFields" | "gameCategoryObtainingTypes"
        ) {
            id(filter["gameCategoryId"].as_str().unwrap_or_default())?;
            if let Some(value) = filter["obtainingTypeId"].as_str() {
                id(value)?;
            }
        }
        if self.mine
            || (matches!(
                self.op,
                "userChats" | "deals" | "testimonials" | "transactions" | "payouts"
            ) && filter.get("userId").is_none())
        {
            filter["userId"] = json!(self.client.account_id().await?)
        }
        let mut pagination = json!({"first":n});
        if let Some(ref a) = self.after {
            pagination["after"] = json!(a)
        }
        self.client
            .request(
                self.op,
                json!({"filter":filter,"pagination":pagination}),
                None,
            )
            .await
    }
    pub async fn send(self) -> Result<Page<T>> {
        self.fetch(self.first).await
    }
    pub fn stream(mut self, mut limit: usize) -> impl Stream<Item = Result<T>> + 'a {
        async_stream::try_stream! {
            let mut seen: HashSet<String> = self.after.clone().into_iter().collect();
            while limit > 0 {
                let page = self.fetch(limit.min(self.first)).await?;
                for item in page.items {
                    yield item;
                    limit -= 1;
                    if limit == 0 { break }
                }
                if limit == 0 || !page.has_next_page { break }
                let cursor = page.end_cursor.filter(|s| !s.is_empty())
                    .ok_or(Error::Protocol("missing pagination cursor"))?;
                if !seen.insert(cursor.clone()) {
                    Err(Error::Protocol("repeated cursor"))?;
                }
                self.after = Some(cursor);
            }
        }
    }
}
impl List<'_, Chat> {
    pub fn filter(mut self, f: ChatFilter) -> Self {
        self.filter = json!(f);
        self
    }
}
impl List<'_, Deal> {
    pub fn filter(mut self, f: DealFilter) -> Self {
        self.filter = json!(f);
        self
    }
}
impl List<'_, Template> {
    pub fn kind(mut self, t: &str) -> Self {
        self.filter["type"] = json!(t);
        self
    }
}
impl List<'_, AutoResponse> {
    pub fn filter(mut self, f: UserFilter) -> Self {
        self.filter = json!(f);
        self
    }
}
impl<'a> Chats<'a> {
    pub fn list(&self) -> List<'a, Chat> {
        List::new(self.0, "userChats", json!({}))
    }
    pub fn search(&self) -> List<'a, Chat> {
        List::new(self.0, "chats", json!({}))
    }
    pub async fn get(&self, v: &str) -> Result<Option<Chat>> {
        self.0.request("chat", json!({"id":id(v)?}), None).await
    }
    pub async fn count(&self, f: ChatFilter) -> Result<u64> {
        self.0
            .request("countChats", json!({"filter":f}), None)
            .await
    }
    pub async fn update(&self, v: &str, changes: UpdateChat) -> Result<Receipt> {
        let mut input = json!(changes);
        input["id"] = json!(id(v)?);
        self.0
            .request("updateChat", json!({"input":input}), None)
            .await
    }
    pub async fn mark_read(&self, v: &str) -> Result<Receipt> {
        self.0
            .request("markChatAsRead", json!({"input":{"chatId":id(v)?}}), None)
            .await
    }
    pub async fn mark_read_if_needed(&self, v: &str) -> Result<bool> {
        if self
            .get(v)
            .await?
            .and_then(|c| c.unread_messages_counter)
            .unwrap_or_default()
            > 0
        {
            self.mark_read(v).await?;
            return Ok(true);
        }
        Ok(false)
    }
}
impl<'a> Messages<'a> {
    pub fn list(&self, chat: &str) -> List<'a, Message> {
        List::new(self.0, "chatMessages", json!({"chatId":chat}))
    }
    pub async fn update(&self, v: &str, text: &str) -> Result<Message> {
        self.0
            .request(
                "updateChatMessage",
                json!({"input":{"id":id(v)?,"text":id(text)?}}),
                None,
            )
            .await
    }
    pub async fn remove(&self, v: &str) -> Result<Receipt> {
        self.0
            .request("removeChatMessage", json!({"id":id(v)?}), None)
            .await
    }
    pub async fn send(
        &self,
        chat: &str,
        text: Option<&str>,
        file: Option<Upload>,
    ) -> Result<Message> {
        let mut input = json!({"chatId":id(chat)?});
        if let Some(t) = text {
            input["text"] = json!(id(t)?)
        } else if file.is_none() {
            return Err(Error::Invalid("text or file required"));
        }
        self.0
            .request(
                "createChatMessage",
                json!({"input":input,"file":null}),
                file,
            )
            .await
    }
    pub async fn upload(&self, chat: &str, file: Upload) -> Result<UploadReceipt> {
        let input = json!({
            "chatId": id(chat)?,
            "clientAttachmentId": uuid::Uuid::new_v4().to_string(),
        });
        self.0
            .request(
                "uploadChatImageIntoTemporaryStore",
                json!({"input":input,"file":null}),
                Some(file),
            )
            .await
    }
    pub async fn send_bulk(&self, m: BulkMessage) -> Result<Receipt> {
        id(&m.text)?;
        self.0
            .request(
                "createChatBulkMessage",
                json!({"input":m,"file":null}),
                None,
            )
            .await
    }
}
impl<'a> Templates<'a> {
    pub fn list(&self) -> List<'a, Template> {
        List::new(
            self.0,
            "messageTemplates",
            json!({"type":"ACTIVE_DEAL_PROBLEM"}),
        )
    }
    pub fn auto_responses(&self) -> List<'a, AutoResponse> {
        List::new(self.0, "chatAutoResponses", json!({}))
    }
}
impl<'a> Deals<'a> {
    /// Seller-only order history with completion and refund times.
    pub fn seller_history(&self) -> List<'a, SellerDeal> {
        let mut list = List::new(self.0, "sellerHistory", json!({"direction":"OUT"}));
        list.mine = true;
        list
    }

    pub fn list(&self) -> List<'a, Deal> {
        List::new(self.0, "deals", json!({}))
    }
    pub async fn get(&self, v: &str) -> Result<Option<Deal>> {
        self.0.request("deal", json!({"id":id(v)?}), None).await
    }
    pub async fn count(&self, f: Option<DealFilter>) -> Result<u64> {
        let filter = match f {
            Some(f) => json!(f),
            None => json!({"userId":self.0.account_id().await?}),
        };
        self.0
            .request("countDeals", json!({"filter":filter}), None)
            .await
    }
    pub async fn create(&self, item: &str, fields: Option<Vec<FieldValue>>) -> Result<Transaction> {
        let mut input = json!({"itemId":id(item)?});
        if let Some(fields) = fields {
            for f in &fields {
                id(&f.id)?;
            }
            input["obtainingFields"] = json!(fields)
        }
        self.0
            .request("createDeal", json!({"input":input}), None)
            .await
    }
    pub async fn update_status(&self, v: &str, status: DealStatus) -> Result<Deal> {
        self.0
            .request(
                "updateDeal",
                json!({"input":{"id":id(v)?,"status":status}}),
                None,
            )
            .await
    }
    pub async fn report_problem(&self, v: &str, kind: &str, description: &str) -> Result<Deal> {
        let input = json!({
            "dealId": id(v)?,
            "problemTypeId": id(kind)?,
            "description": id(description)?
        });
        self.0
            .request("reportDealProblem", json!({"input":input}), None)
            .await
    }
    pub async fn resolve_problem(&self, v: &str) -> Result<Deal> {
        self.0
            .request(
                "resolveDealProblem",
                json!({"input":{"dealId":id(v)?}}),
                None,
            )
            .await
    }
}

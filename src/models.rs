pub use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use serde_json::Value;

fn identifier<'de, D: serde::Deserializer<'de>>(d: D) -> Result<String, D::Error> {
    let id = String::deserialize(d)?;
    if id.trim().is_empty() {
        return Err(serde::de::Error::custom("empty identifier"));
    }
    Ok(id)
}

macro_rules! model {
    ($name:ident { $($(#[$attr:meta])* $field:ident: $ty:ty),* }) => {
        #[derive(Debug, Clone, Serialize, Deserialize)]
        #[serde(rename_all = "camelCase")]
        pub struct $name {
            #[serde(deserialize_with = "identifier")]
            pub id: String,
            $(
                $(#[$attr])*
                #[serde(skip_serializing_if = "Option::is_none")]
                pub $field: Option<$ty>,
            )*
        }
    };
}
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Reputation {
    pub rating: Option<Decimal>,
    pub testimonial_counter: Option<u64>,
}

model!(User {
    username: String,
    rating: Decimal,
    testimonial_counter: u64,
    profile: Reputation,
    #[serde(rename = "avatarURL")]
    avatar_url: String,
    unread_chats_counter: u64,
    role: String,
    is_online: bool,
    is_blocked: bool,
    is_vip: bool,
    balance: Balance,
    has_enabled_notifications: bool
});
pub type Profile = User;
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Balance {
    pub id: Option<String>,
    pub value: Option<Decimal>,
    pub frozen: Option<Decimal>,
    pub available: Option<Decimal>,
    pub withdrawable: Option<Decimal>,
    pub pending_income: Option<Decimal>,
}
model!(Chat {
    status: String,
    bookmarked: bool,
    unread_messages_counter: u64,
    last_message: Box<Message>,
    participants: Vec<User>,
    r#type: String
});
impl Chat {
    pub fn participants(&self) -> &[User] {
        self.participants.as_deref().unwrap_or_default()
    }
}
model!(Message {
    text: String,
    user: Box<User>,
    deal: Box<Deal>,
    file: Attachment,
    images: Vec<Attachment>,
    image_links: Vec<String>,
    is_read: bool,
    is_bulk_messaging: bool,
    created_at: String
});
model!(Attachment {
    url: String,
    filename: String,
    mime: String
});
model!(Item {
    name: String,
    slug: String,
    price: Decimal,
    raw_price: Decimal,
    description: String,
    seller_type: String,
    may_be_published: bool,
    created_at: String,
    priority: Value,
    priority_position: i64,
    views_counter: u64,
    deals_counter: u64,
    attachment: Box<Attachment>,
    attachments: Vec<Attachment>,
    game: Box<ItemReference>,
    category: Box<ItemReference>,
    obtaining_type: Box<ObtainingType>,
    data_fields: Vec<DataField>,
    attributes: Value,
    comment: String,
    status: String,
    user: Box<User>
});
model!(Deal {
    status: String,
    status_description: String,
    has_problem: bool,
    direction: String,
    user: Box<User>,
    item: Box<Item>,
    chat: Box<Chat>,
    testimonial: Value,
    created_at: String
});
impl Deal {
    pub fn buyer(&self) -> Option<&User> {
        self.user
            .as_deref()
            .filter(|_| self.direction.as_deref() == Some("OUT"))
    }
    pub fn seller(&self) -> Option<&User> {
        self.item.as_ref()?.user.as_deref()
    }
}
// Minimal rows for a seller's own history. No buyer or payment account data.
model!(SellerDeal {
    direction: String,
    status: String,
    completed_at: String,
    logs: Vec<SaleLog>,
    item: SaleItem,
    transaction: Receipt
});
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SaleLog {
    pub event: Option<String>,
    pub created_at: Option<String>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SaleItem {
    pub id: Option<String>,
    pub name: Option<String>,
    pub price: Option<Decimal>,
}
model!(SellerCredit {
    operation: String,
    direction: String,
    status: String,
    value: Decimal,
    fee: Decimal,
    status_expiration_date: String,
    props: CreditProps
});
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CreditProps {
    pub deal_id: Option<String>,
    pub already_spent: Option<Value>,
}

model!(Transaction {
    value: Decimal,
    fee: Decimal,
    status_description: String,
    verified_at: String,
    completed_at: String,
    operation: String,
    direction: String,
    provider_id: String,
    status: String,
    payment_method_id: String,
    status_expiration_date: String,
    created_at: String
});
model!(Template {
    text: String,
    r#type: String
});
model!(AutoResponse {
    question: String,
    answer: String
});
model!(Receipt {});
#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct UploadReceipt {
    pub client_attachment_id: String,
    pub url: Option<String>,
    pub id: Option<String>,
    pub expires_at: Option<String>,
}
pub struct Upload {
    pub name: String,
    pub mime: String,
    pub bytes: Vec<u8>,
}
#[derive(Debug, Clone, Copy, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DealStatus {
    Pending,
    Paid,
    Sent,
    Confirmed,
    ConfirmedAutomatically,
    RolledBack,
}

#[derive(Default, Debug, Clone, Serialize)]
#[serde(untagged)]
pub enum Field<T> {
    #[default]
    Omitted,
    Null,
    Set(T),
}
impl<T> Field<T> {
    fn omitted(&self) -> bool {
        matches!(self, Self::Omitted)
    }
}
macro_rules! input {
    ($name:ident { $($field:ident: $ty:ty),* }) => {
        #[derive(Default, Debug, Clone, Serialize)]
        #[serde(rename_all = "camelCase")]
        pub struct $name {
            $(
                #[serde(skip_serializing_if = "Field::omitted")]
                pub $field: Field<$ty>,
            )*
        }
    };
}
input!(ChatFilter {
    user_id: String,
    status: String,
    bookmarked: bool
});
input!(DealFilter {
    user_id: String,
    status: String,
    direction: String
});
input!(UpdateChat {
    status: String,
    bookmarked: bool
});
input!(UserFilter { user_id: String });
input!(Button {
    text: String,
    url: String,
    r#type: String
});
#[derive(Serialize)]
pub struct BulkMessage {
    pub text: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub selector: Option<ChatFilter>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub buttons: Option<Vec<Button>>,
}
#[derive(Debug, Clone, Serialize)]
pub struct FieldValue {
    pub id: String,
    pub value: String,
}
#[derive(Debug)]
pub struct Page<T> {
    pub items: Vec<T>,
    pub end_cursor: Option<String>,
    pub has_next_page: bool,
    pub total_count: Option<u64>,
}
#[derive(Deserialize)]
struct Edge<T> {
    node: Option<T>,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Info {
    end_cursor: Option<String>,
    has_next_page: bool,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Connection<T> {
    edges: Vec<Option<Edge<T>>>,
    page_info: Info,
    total_count: Option<u64>,
}
impl<'de, T: Deserialize<'de>> Deserialize<'de> for Page<T> {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        let c = Connection::<T>::deserialize(d)?;
        Ok(Self {
            items: c
                .edges
                .into_iter()
                .flatten()
                .filter_map(|e| e.node)
                .collect(),
            end_cursor: c.page_info.end_cursor,
            has_next_page: c.page_info.has_next_page,
            total_count: c.total_count,
        })
    }
}

// List responses sometimes select only the name of a game or category.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ItemReference {
    pub id: Option<String>,
    pub slug: Option<String>,
    pub name: Option<String>,
}
model!(Game {
    name:String,
    slug:String,
    r#type:String,
    categories:Vec<Category>,
    logo:Attachment,
    banner:Attachment,
    is_new:bool,
    created_at:String
});
model!(Category {
    name:String,
    slug:String,
    options:Vec<CategoryOption>,
    use_custom_obtaining:bool
});
model!(CategoryOption {
    group: String,
    label: String,
    r#type: String,
    field: String,
    value: Value,
    value_range_limit: Value,
    multiple: bool
});
model!(ObtainingType {
    name: String,
    description: String,
    game_category_id: String,
    instruction_for_buyer: String,
    instruction_for_seller: String,
    fee_multiplier: Decimal,
    agreements: Value,
    props: Value
});
model!(DataField {
    label: String,
    name: String,
    r#type: String,
    input_type: String,
    copyable: bool,
    hidden: bool,
    required: bool,
    value: Value,
    validation_rules: Value
});
model!(Priority {
    name: String,
    price: Decimal,
    r#type: String,
    period: Value,
    price_range: Value
});
model!(Review {
    rating:u8,
    text:String,
    status:String,
    creator:Box<User>,
    user:Box<User>,
    deal:Box<Deal>,
    created_at:String,
    updated_at:String
});
input!(ItemFilter {
    user_id:String,
    game_id:String,
    category_id:String,
    status:Vec<String>,
    with_official:bool
});
input!(GameFilter { name: String });
input!(UpdateReview {
    rating: u8,
    text: String
});
input!(UpdateItem {
    name:String,
    description:String,
    price:Decimal,
    data_fields:Vec<FieldValue>,
    attributes:Vec<FieldValue>,
    comment:String
});
#[derive(Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct CreateItem {
    pub game_category_id: String,
    pub name: String,
    #[serde(with = "rust_decimal::serde::arbitrary_precision")]
    pub price: Decimal,
    pub description: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub obtaining_type_id: Option<String>,
    pub data_fields: Vec<FieldValue>,
    pub attributes: Vec<FieldValue>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub comment: Option<String>,
}
#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PublishItem {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub priority_status_id: Option<String>,
    pub provider_id: String,
}
impl Default for PublishItem {
    fn default() -> Self {
        Self {
            priority_status_id: None,
            provider_id: "LOCAL".into(),
        }
    }
}
#[derive(Debug)]
pub struct Outcome<T> {
    pub key: String,
    pub result: crate::Result<T>,
}
pub type BatchResult<T> = Vec<Outcome<T>>;

input!(FinanceFilter {
    user_id: String,
    status: String,
    direction: String,
    operation: String
});

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Card {
    #[serde(deserialize_with = "identifier")]
    pub id: String,
    pub card_first_six: Option<String>,
    pub card_last_four: Option<String>,
    pub card_type: Option<String>,
    pub is_chosen: Option<bool>,
}
impl std::fmt::Debug for Card {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Card")
            .field("is_chosen", &self.is_chosen)
            .finish_non_exhaustive()
    }
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Payout {
    #[serde(deserialize_with = "identifier")]
    pub id: String,
    pub status: Option<String>,
    pub value: Option<Decimal>,
    pub provider_id: Option<String>,
    pub payment_gateway: Option<String>,
    pub remote_id: Option<String>,
    pub to: Option<Value>,
    pub created_at: Option<String>,
    pub completed_at: Option<String>,
}
impl std::fmt::Debug for Payout {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Payout")
            .field("status", &self.status)
            .finish_non_exhaustive()
    }
}
/// Extra fields required by the selected provider. Use the original GraphQL names.
pub type ProviderInput = serde_json::Map<String, Value>;
pub struct Payment {
    pub value: Decimal,
    pub provider_id: String,
    pub fields: ProviderInput,
}
impl Payment {
    pub fn new(value: Decimal, provider_id: impl Into<String>) -> Self {
        Self {
            value,
            provider_id: provider_id.into(),
            fields: ProviderInput::new(),
        }
    }
}

//! Asynchronous Playerok SDK. See the examples for session and event lifetimes.
mod auth;
mod client;
mod events;
pub mod models;
mod services;
mod session;
mod storage;
mod transport;
mod websocket;
pub use auth::EmailLogin;
pub use client::{Client, ClientBuilder};
pub use events::{Delivery, Event, EventStream};
pub use models::*;
pub use services::*;
pub use session::SessionChange;
pub use storage::Storage;
include!(concat!(env!("OUT_DIR"), "/registry.rs"));

pub type Result<T> = std::result::Result<T, Error>;
#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("invalid argument: {0}")]
    Invalid(&'static str),
    #[error("authentication failed or session changed")]
    Authentication,
    #[error("permission denied")]
    Forbidden,
    #[error("rate limited")]
    RateLimited,
    #[error("transport failed")]
    Transport,
    #[error("HTTP status {0}")]
    Http(u16),
    #[error("GraphQL failure: {0}")]
    Graphql(String),
    #[error("invalid response: {0}")]
    Protocol(&'static str),
    #[error("unknown outcome of {0}, verify before retrying")]
    UnknownMutationResult(&'static str),
    #[error("checkpoint operation failed")]
    Storage,
    #[error("event stream already active")]
    AlreadyListening,
    #[error("snapshot limit exceeded")]
    Overflow,
}

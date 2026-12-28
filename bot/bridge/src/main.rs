//! Production entry point. Test endpoints are confined to the protocol test target.
use playerok_sdk::*;
use serde_json::json;
use std::io::IsTerminal;
use tokio::io::{AsyncBufReadExt, BufReader};
use vexel_bridge::{emit, error, serve};

// A candidate session has no stream, SQLite access, or mutation dispatcher.
async fn preview() -> std::result::Result<(), Box<dyn std::error::Error>> {
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    let header = lines.next_line().await?.ok_or(Error::Authentication)?;
    let client = Client::builder()
        .cookies(header)
        .track_session_updates(true)
        .attempts(1)
        .timeout(std::time::Duration::from_secs(12))
        .build()
        .await?;
    let viewer = client.profile().get().await?;
    let details = match client.users().get(&viewer.id).await {
        Ok(Some(user)) if user.id == viewer.id => Some(user),
        Ok(Some(_)) | Err(Error::Authentication) => return Err(Error::Authentication.into()),
        _ => None,
    };
    let balance = match client.profile().balance().await {
        Ok(Some(v)) => Some(v),
        Err(Error::Authentication) => return Err(Error::Authentication.into()),
        _ => viewer.balance,
    };
    let profile = details
        .as_ref()
        .and_then(|u| u.profile.as_ref())
        .or(viewer.profile.as_ref());
    let update = client.accept_session_change(&viewer.id).await?;
    emit(json!({
        "id":viewer.id,
        "username":viewer.username,
        "rating":details.as_ref().and_then(|u|u.rating).or_else(||profile.and_then(|p|p.rating)),
        "reviews":details.as_ref().and_then(|u|u.testimonial_counter)
            .or_else(||profile.and_then(|p|p.testimonial_counter)),
        "balance":balance.as_ref().and_then(|b|b.value),
        "withdrawable":balance.and_then(|b|b.withdrawable),
        "sessionUpdate":update
    }))?;
    Ok(())
}

async fn run() -> std::result::Result<(), Box<dyn std::error::Error>> {
    // This private channel may carry verified session changes to the parent process.
    if std::io::stdout().is_terminal() || std::io::stdin().is_terminal() {
        return Err("pipes required".into());
    }
    if std::env::args().nth(1).as_deref() == Some("--preview") {
        return preview().await;
    }
    let client = Client::builder()
        .cookies_file(std::env::var_os("VEXEL_COOKIES").ok_or("cookies")?)
        .storage(Storage::Sqlite(
            std::env::var_os("VEXEL_DB").ok_or("db")?.into(),
        ))
        .mark_read_on_start(false)
        .track_session_updates(true)
        .include_reviews(true)
        .build()
        .await?;
    serve(client).await
}

#[tokio::main]
async fn main() {
    if let Err(e) = run().await {
        let reason = e.downcast_ref::<Error>().map(error).unwrap_or("bridge");
        let _ = emit(json!({"fatal":reason}));
        std::process::exit(1)
    }
}

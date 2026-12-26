//! Read-only live check. No identity, payloads, or server error text in output.
use playerok_sdk::{Client, Error, Event};
use std::time::Duration;
use tokio::time::timeout;

fn category(error: &Error) -> &'static str {
    match error {
        Error::Authentication => "authentication",
        Error::Forbidden => "forbidden",
        Error::RateLimited => "rate limited",
        Error::Transport => "transport",
        Error::Http(_) => "HTTP",
        Error::Graphql(_) => "GraphQL",
        Error::Protocol(_) => "protocol",
        Error::Overflow => "snapshot limit",
        _ => "SDK",
    }
}

async fn check() -> playerok_sdk::Result<bool> {
    let path = std::env::var_os("PLAYEROK_COOKIES_FILE").ok_or(Error::Authentication)?;
    let client = Client::builder()
        .cookies_file(path)
        .mark_read_on_start(false)
        .attempts(1)
        .timeout(Duration::from_secs(15))
        .build()
        .await?;
    client.account_id().await?;
    println!("profile: ok");
    client.chats().list().first(1).send().await?;
    println!("chats: ok");
    client.deals().list().first(1).send().await?;
    println!("deals: ok");
    let mut stream = client.events().await?;
    let mut ready = false;
    let mut connected = false;
    let mut gap = false;
    let result = timeout(Duration::from_secs(60), async {
        while let Some(delivery) = stream.next().await {
            match delivery?.event {
                Event::Ready => ready = true,
                Event::Connected => connected = true,
                Event::Gap { .. } => {
                    gap = true;
                    break;
                }
                _ => {}
            }
        }
        Ok::<(), Error>(())
    })
    .await;
    stream.close().await;
    println!("snapshot_ready={ready} websocket_ack={connected} gap={gap}");
    if let Ok(status) = result {
        status?;
        return Ok(false);
    }
    Ok(ready && connected && !gap)
}

#[tokio::main]
async fn main() -> std::process::ExitCode {
    match check().await {
        Ok(true) => std::process::ExitCode::SUCCESS,
        result => {
            if let Err(error) = result {
                eprintln!("check failed: {}", category(&error));
            }
            std::process::ExitCode::FAILURE
        }
    }
}

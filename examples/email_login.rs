//! Sends a real login code only when explicitly run. No session is written to disk.
use playerok_sdk::Client;
use tokio::io::{AsyncBufReadExt, BufReader};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut input = BufReader::new(tokio::io::stdin()).lines();
    eprintln!("Email аккаунта Playerok:");
    let email = input.next_line().await?.ok_or("Не указан email")?;
    let pending = Client::builder().request_email_code(&email).await?;
    eprintln!("Код из письма (ввод виден в терминале):");
    let code = input.next_line().await?.ok_or("Не указан код")?;
    let _client = pending.verify(&code).await?;
    println!("Сессия подтверждена");
    Ok(())
}

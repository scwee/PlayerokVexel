use playerok_sdk::Client;

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let client = Client::builder()
        .cookies_file(std::env::var("PLAYEROK_COOKIES_FILE")?)
        .build()
        .await?;
    let profile = client.profile().get().await?;
    println!("{}", profile.username.as_deref().unwrap_or(&profile.id));
    let page = client.chats().list().first(20).send().await?;
    println!("Чатов на странице: {}", page.items.len());
    Ok(())
}

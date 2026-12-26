use playerok_sdk::{Client, Event};

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let builder = Client::builder()
        .cookies_file(std::env::var("PLAYEROK_COOKIES_FILE")?)
        .mark_read_on_start(false);
    #[cfg(feature = "sqlite")]
    let builder = builder.storage(playerok_sdk::Storage::Sqlite(
        std::env::var("PLAYEROK_DB")?.into(),
    ));
    let client = builder.build().await?;
    let claimed = client.claimed_events().await?;
    if !claimed.is_empty() {
        eprintln!("Требуют сверки: {}", claimed.len())
    }
    let mut stream = client.events().await?;
    while let Some(delivery) = stream.next().await {
        let delivery = delivery?;
        match &delivery.event {
            Event::Ready => println!("Первый снимок сохранён"),
            Event::Connected => println!("Соединение WebSocket установлено"),
            Event::Gap { .. } => eprintln!("Обнаружен пропуск событий"),
            Event::Message { .. } => println!("Новое сообщение"),
            _ => {}
        }
        delivery.ack().await?;
    }
    Ok(())
}

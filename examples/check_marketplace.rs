//! Check the read-only 0.2 endpoints without printing user or item data.
use playerok_sdk::{Client, Error, Result};

async fn check() -> Result<()> {
    let path = std::env::var_os("PLAYEROK_COOKIES_FILE").ok_or(Error::Authentication)?;
    let client = Client::builder()
        .cookies_file(path)
        .mark_read_on_start(false)
        .attempts(1)
        .build()
        .await?;
    let items = client.items().mine().first(3).send().await?;
    println!("items.mine: ok");
    if let Some(item) = items.items.first() {
        client
            .items()
            .get(&item.id)
            .await?
            .ok_or(Error::Protocol("item"))?;
        println!("item: ok");
        if let Some(price) = item.price {
            client.items().priorities(&item.id, price).await?;
            println!("priorities: ok");
        }
    }
    client.reviews().list().first(3).send().await?;
    println!("reviews: ok");
    let catalog = client.catalog();
    let games = catalog.games().first(5).send().await?;
    println!("games: ok");
    let Some(game) = games.items.first() else {
        return Ok(());
    };
    let game = catalog
        .game(&game.id)
        .await?
        .ok_or(Error::Protocol("game"))?;
    println!("game: ok");
    if let Some(category) = game.categories.as_deref().and_then(|list| list.first()) {
        catalog
            .category(&category.id)
            .await?
            .ok_or(Error::Protocol("category"))?;
        println!("category: ok");
        let types = catalog
            .obtaining_types(&category.id)
            .first(5)
            .send()
            .await?;
        println!("obtaining_types: ok");
        let mut fields = catalog.data_fields(&category.id);
        if let Some(kind) = types.items.first() {
            fields = fields.obtaining_type(&kind.id);
        }
        fields.first(5).send().await?;
        println!("data_fields: ok");
    }
    Ok(())
}
#[tokio::main]
async fn main() -> std::process::ExitCode {
    match check().await {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(e) => {
            if matches!(e, Error::Graphql(_)) {
                eprintln!("GraphQL error")
            } else {
                eprintln!("{e}")
            }
            std::process::ExitCode::FAILURE
        }
    }
}

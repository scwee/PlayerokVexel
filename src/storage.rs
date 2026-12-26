use crate::{events::Snapshot, *};
#[cfg(feature = "sqlite")]
use rusqlite::{Connection, OptionalExtension, params};
use std::sync::Arc;
#[derive(Default)]
pub enum Storage {
    #[default]
    Memory,
    #[cfg(feature = "sqlite")]
    Sqlite(std::path::PathBuf),
}
#[derive(Clone)]
pub(crate) struct Store {
    #[cfg(feature = "sqlite")]
    db: Option<Arc<std::sync::Mutex<Connection>>>,
    pub account: Arc<str>,
}
impl Store {
    pub async fn open(client: &Client) -> Result<Self> {
        client
            .0
            .store
            .get_or_try_init(|| Self::connect(client))
            .await
            .cloned()
    }
    async fn connect(client: &Client) -> Result<Self> {
        let account = Arc::from(client.account_id().await?);
        #[cfg(feature = "sqlite")]
        let db = match &client.0.config.storage {
            Storage::Memory => None,
            Storage::Sqlite(path) => {
                let path = path.clone();
                let connection = tokio::task::spawn_blocking(move || open_sqlite(path))
                    .await
                    .map_err(|_| Error::Storage)??;
                Some(Arc::new(std::sync::Mutex::new(connection)))
            }
        };
        Ok(Self {
            account,
            #[cfg(feature = "sqlite")]
            db,
        })
    }
    #[cfg(feature = "sqlite")]
    async fn run<T: Send + 'static>(
        &self,
        f: impl FnOnce(&mut Connection, &str) -> rusqlite::Result<T> + Send + 'static,
    ) -> Result<T> {
        let db = self.db.clone().ok_or(Error::Storage)?;
        let account = self.account.clone();
        tokio::task::spawn_blocking(move || {
            let mut c = db.lock().map_err(|_| Error::Storage)?;
            f(&mut c, &account).map_err(|_| Error::Storage)
        })
        .await
        .map_err(|_| Error::Storage)?
    }
    pub async fn load(&self) -> Result<Snapshot> {
        #[cfg(feature = "sqlite")]
        if self.db.is_some() {
            return self
                .run(|c, a| {
                    let s: Option<String> = c
                        .query_row(
                            "SELECT state FROM sdk_snapshots WHERE account=?",
                            [a],
                            |r| r.get(0),
                        )
                        .optional()?;
                    s.map(|s| serde_json::from_str(&s).map_err(|_| rusqlite::Error::InvalidQuery))
                        .transpose()
                        .map(Option::unwrap_or_default)
                })
                .await;
        }
        Ok(Snapshot::default())
    }
    pub async fn commit(
        &self,
        state: Arc<Snapshot>,
        batch: Vec<Delivery>,
    ) -> Result<Vec<Delivery>> {
        #[cfg(feature = "sqlite")]
        if self.db.is_some() {
            return self
                .run(move |c, a| {
                    let tx = c.transaction()?;
                    let json = serde_json::to_string(&state.as_ref())
                        .map_err(|_| rusqlite::Error::InvalidQuery)?;
                    tx.execute(
                        "INSERT OR REPLACE INTO sdk_snapshots VALUES(?,?)",
                        params![a, json],
                    )?;
                    for d in &batch {
                        let payload = serde_json::to_string(&d.event)
                            .map_err(|_| rusqlite::Error::InvalidQuery)?;
                        tx.execute(
                            "INSERT OR IGNORE INTO sdk_queue(account,key,payload) VALUES(?,?,?)",
                            params![a, d.key, payload],
                        )?;
                    }
                    tx.commit()?;
                    Ok(batch)
                })
                .await;
        }
        drop(state);
        Ok(batch)
    }
    pub async fn pending(
        &self,
        claimed: bool,
        after: i64,
        limit: i64,
    ) -> Result<Vec<(i64, Delivery)>> {
        #[cfg(feature = "sqlite")]
        if self.db.is_some() {
            let store = self.clone();
            return self
                .run(move |c, account| {
                    let sql = "SELECT rowid,key,payload FROM sdk_queue
                           WHERE account=? AND claimed=? AND rowid>? ORDER BY rowid LIMIT ?";
                    let mut query = c.prepare(sql)?;
                    let rows = query.query_map(params![account, claimed, after, limit], |row| {
                        let payload: String = row.get(2)?;
                        let event = serde_json::from_str(&payload)
                            .map_err(|_| rusqlite::Error::InvalidQuery)?;
                        let delivery = Delivery {
                            store: store.clone(),
                            key: row.get(1)?,
                            event,
                        };
                        Ok((row.get(0)?, delivery))
                    })?;
                    rows.collect()
                })
                .await;
        }
        let _ = (claimed, after, limit);
        Ok(vec![])
    }
    pub async fn change(&self, key: &str, ack: bool) -> Result<bool> {
        #[cfg(feature = "sqlite")]
        if self.db.is_some() {
            let k = key.to_owned();
            return self
                .run(move |c, a| {
                    let sql = if ack {
                        "DELETE FROM sdk_queue WHERE account=? AND key=? AND claimed=1"
                    } else {
                        "UPDATE sdk_queue SET claimed=1 WHERE account=? AND key=? AND claimed=0"
                    };
                    Ok(c.execute(sql, params![a, k])? == 1)
                })
                .await;
        }
        let _ = (key, ack);
        Ok(true)
    }
}

#[cfg(feature = "sqlite")]
fn open_sqlite(path: std::path::PathBuf) -> Result<Connection> {
    if path.to_str() != Some(":memory:") {
        let mut opts = std::fs::OpenOptions::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        opts.create(true)
            .append(true)
            .open(&path)
            .map_err(|_| Error::Storage)?;
    }
    let db = Connection::open(path).map_err(|_| Error::Storage)?;
    db.execute_batch(
        "
        CREATE TABLE IF NOT EXISTS sdk_snapshots(
            account TEXT PRIMARY KEY, state TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sdk_queue(
            account TEXT NOT NULL,
            key TEXT NOT NULL,
            payload TEXT NOT NULL,
            claimed INTEGER DEFAULT 0,
            PRIMARY KEY(account,key)
        );
    ",
    )
    .map_err(|_| Error::Storage)?;
    Ok(db)
}

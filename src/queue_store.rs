use crate::{
    Data, Error,
    media::Info,
    player::{Item, State},
    serenity::{GuildId, UnavailableGuild},
};
use serde::{Deserialize, Serialize, Serializer};
use sqlx::SqlitePool;
use std::collections::VecDeque;
use tracing::warn;

// Only durable references belong here, never media leases or playback handles.
#[derive(Serialize, Deserialize)]
struct Track<I, R> {
    info: I,
    requester: R,
    karaoke: bool,
}

pub async fn init(db: &SqlitePool) -> Result<(), Error> {
    sqlx::query("CREATE TABLE IF NOT EXISTS playback_queues(guild INTEGER PRIMARY KEY, tracks BLOB NOT NULL)")
        .execute(db)
        .await?;
    Ok(())
}

pub async fn save(db: &SqlitePool, guild: GuildId, state: &State) -> Result<(), Error> {
    let current = state.current.as_ref().filter(|a| !a.stop.is_cancelled());
    if current.is_none() && state.queue.is_empty() {
        sqlx::query("DELETE FROM playback_queues WHERE guild = ?")
            .bind(guild.get() as i64)
            .execute(db)
            .await?;
        return Ok(());
    }
    let first = current.map(|a| Track {
        info: &a.info,
        requester: &a.requester,
        karaoke: a.karaoke,
    });
    let waiting = state.queue.iter().map(|item| Track {
        info: &item.info,
        requester: &item.requester,
        karaoke: item.karaoke(),
    });
    let mut bytes = Vec::new();
    serde_json::Serializer::new(&mut bytes).collect_seq(first.into_iter().chain(waiting))?;
    sqlx::query("INSERT INTO playback_queues(guild, tracks) VALUES (?, ?) ON CONFLICT(guild) DO UPDATE SET tracks = excluded.tracks")
        .bind(guild.get() as i64)
        .bind(bytes)
        .execute(db)
        .await?;
    Ok(())
}

fn decode(bytes: &[u8]) -> Result<VecDeque<Item>, serde_json::Error> {
    let tracks: Vec<Track<Info, String>> = serde_json::from_slice(bytes)?;
    Ok(tracks
        .into_iter()
        .map(|track| Item {
            info: track.info,
            requester: track.requester,
            instrumental: None,
            restored_karaoke: track.karaoke,
        })
        .collect())
}

// Framework setup runs before commands. Leave voice and text unset until /resume.
pub async fn restore(data: &Data, guilds: &[UnavailableGuild]) -> Result<(), Error> {
    let rows: Vec<(i64, Vec<u8>)> = sqlx::query_as("SELECT guild, tracks FROM playback_queues")
        .fetch_all(&data.db)
        .await?;
    for (id, bytes) in rows {
        let Some(server) = guilds.iter().find(|g| g.id.get() == id as u64) else {
            continue;
        };
        let guild = server.id;
        if !data.accepts(guild) {
            continue;
        }
        let mut queue = match decode(&bytes) {
            Ok(queue) => queue,
            Err(error) => {
                warn!(%guild, %error, "Ignoring unreadable playback queue");
                continue;
            }
        };
        let music = data.enabled(guild, "music").await?;
        let karaoke = data.enabled(guild, "karaoke").await?;
        let count = queue.len();
        queue.retain(|item| if item.karaoke() { karaoke } else { music });
        let room = data.player.room(guild).await;
        let mut state = room.state.lock().await;
        state.queue = queue;
        if state.queue.len() != count {
            save(&data.db, guild, &state).await?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::player::Active;
    use tokio_util::sync::CancellationToken;

    async fn read(db: &SqlitePool, guild: GuildId) -> Result<VecDeque<Item>, Error> {
        let bytes: Vec<u8> =
            sqlx::query_scalar("SELECT tracks FROM playback_queues WHERE guild = ?")
                .bind(guild.get() as i64)
                .fetch_one(db)
                .await?;
        Ok(decode(&bytes)?)
    }

    #[tokio::test]
    async fn restart_keeps_order_and_karaoke_but_not_skips_or_cleared_rooms() -> Result<(), Error> {
        let db = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await?;
        init(&db).await?;
        let guild = GuildId::new(1);
        let other = GuildId::new(2);
        let info = |url: &str| Info {
            title: "same title".into(),
            webpage_url: url.into(),
            ..Default::default()
        };
        let mut live = State::default();
        live.current = Some(Active {
            info: info("first"),
            requester: "Alice".into(),
            karaoke: true,
            lyrics: true,
            handle: None,
            offset: 0,
            paused: false,
            stop: CancellationToken::new(),
        });
        for url in ["second", "third"] {
            live.queue.push_back(Item {
                info: info(url),
                requester: url.into(),
                instrumental: None,
                restored_karaoke: url == "third",
            });
        }
        save(&db, guild, &live).await?;
        assert!(live.skip());
        save(&db, other, &live).await?;
        let mut restored = State::default();
        restored.queue = read(&db, guild).await?;
        assert!(restored.saved());
        assert_eq!(restored.queue[0].info.webpage_url, "first");
        assert_eq!(restored.queue[0].requester, "Alice");
        assert!(restored.queue[0].karaoke());
        assert!(restored.queue[0].instrumental.is_none());
        assert_eq!(restored.queue[1].info.webpage_url, "second");
        assert!(!restored.queue[1].karaoke());
        assert_eq!(restored.queue[2].requester, "third");
        assert!(restored.queue[2].karaoke());
        restored.queue.clear();
        save(&db, guild, &restored).await?;
        let ids: Vec<i64> = sqlx::query_scalar("SELECT guild FROM playback_queues")
            .fetch_all(&db)
            .await?;
        assert_eq!(ids, [2]);
        let remaining = read(&db, other).await?;
        assert_eq!(remaining.len(), 2);
        assert_eq!(remaining[0].info.webpage_url, "second");
        Ok(())
    }
}

use crate::{Data, Error, serenity, webhooks::Post};
use serenity::{
    ButtonStyle, ChannelId, Context, CreateActionRow, CreateButton, CreateEmbed, CreateEmbedFooter,
    GuildId, MessageId,
};
use sqlx::SqlitePool;
use std::{
    collections::HashMap,
    fmt::Write,
    path::Path,
    sync::{Arc, Weak},
};
use tokio::sync::{Mutex, OwnedMutexGuard};

pub struct Snapshot {
    pub voice: Option<ChannelId>,
    pub title: Option<String>,
    pub duration: Option<u64>,
    pub elapsed: u64,
    pub requester: String,
    pub paused: bool,
    pub looping: bool,
    pub lyrics: bool,
    pub queued: usize,
    pub notice: String,
}

fn duration(seconds: u64) -> String {
    let (hours, minutes, seconds) = (seconds / 3600, seconds / 60 % 60, seconds % 60);
    if hours == 0 {
        format!("{minutes}:{seconds:02}")
    } else {
        format!("{hours}:{minutes:02}:{seconds:02}")
    }
}

pub const SHOW_COMMANDS: &str = "playback:commands";

pub fn controls() -> Vec<CreateActionRow> {
    vec![CreateActionRow::Buttons(vec![
        CreateButton::new(SHOW_COMMANDS)
            .label("Show commands")
            .style(ButtonStyle::Primary),
    ])]
}

impl Snapshot {
    fn for_guild(&self, ctx: &Context, guild: GuildId) -> CreateEmbed {
        let server = ctx.cache.guild(guild);
        let voice = self.voice.and_then(|id| server.as_ref()?.channels.get(&id));
        self.embed(voice.map(|ch| ch.name.as_str()))
    }

    fn embed(&self, voice_name: Option<&str>) -> CreateEmbed {
        let track = self.voice.and(self.title.as_deref());
        let status = match (self.voice, track) {
            (None, _) => "Disconnected",
            (Some(_), None) => "Idle",
            (_, Some(_)) if self.paused => "Paused",
            _ => "Now playing",
        };
        let mut description = self.notice.clone();
        if !description.is_empty() {
            description.push_str("\n\n");
        }
        if let Some(title) = track {
            write!(
                description,
                "**{title}**\nRequested by {}\n\n",
                self.requester
            )
            .unwrap();
            if let Some(total) = self.duration.filter(|&d| d > 0) {
                let elapsed = self.elapsed.min(total);
                let filled = (u128::from(elapsed) * 20 / u128::from(total)) as usize;
                description.push('`');
                for index in 0..=20 {
                    description.push(match index.cmp(&filled) {
                        std::cmp::Ordering::Less => '━',
                        std::cmp::Ordering::Equal => '●',
                        std::cmp::Ordering::Greater => '─',
                    });
                }
                write!(
                    description,
                    "`\n`{} / {}`",
                    duration(elapsed),
                    duration(total)
                )
                .unwrap();
            } else {
                description.push_str("`LIVE / unknown duration`");
            }
        } else {
            description.push_str("Use `/play` or `/karaoke` to add a song.");
        }
        if description.len() > 4096
            && let Some((end, _)) = description.char_indices().nth(4096)
        {
            description.truncate(end);
        }
        let toggle = |enabled| if enabled { "On" } else { "Off" };
        let mut embed = CreateEmbed::new()
            .title(format!("Playback · {status}"))
            .description(description)
            .field("Loop", toggle(self.looping), true)
            .field("Queued", self.queued.to_string(), true)
            .field("Lyrics", toggle(track.is_some() && self.lyrics), true);
        if let Some(voice) = self.voice {
            let text = match voice_name {
                Some(name) => format!("Voice: {name}"),
                None => format!("Voice: {voice}"),
            };
            embed = embed.footer(CreateEmbedFooter::new(text));
        }
        embed
    }
}

pub struct Panels {
    db: SqlitePool,
    locks: Mutex<HashMap<GuildId, Weak<Mutex<()>>>>,
}

const SAVE: &str = "INSERT INTO playback_panels (guild_id, channel_id, message_id) VALUES (?, ?, ?)
    ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id, message_id=excluded.message_id";

impl Panels {
    pub async fn new(db: &SqlitePool) -> Result<Self, Error> {
        let path = std::env::var_os("PLAYBACK_PANEL_FILE")
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| "playback_panels.json".into());
        Self::open(db, Path::new(&path)).await
    }

    async fn open(db: &SqlitePool, path: &Path) -> Result<Self, Error> {
        // An empty table after the last panel was forgotten is still migrated.
        let mut tx = db.begin_with("BEGIN IMMEDIATE").await?;
        let migrated: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='playback_panels')",
        ).fetch_one(&mut *tx).await?;
        if !migrated {
            #[derive(serde::Deserialize)]
            struct LegacyPost {
                channel_id: ChannelId,
                message_id: MessageId,
            }
            sqlx::query(
                "CREATE TABLE playback_panels (
                guild_id INTEGER PRIMARY KEY CHECK(guild_id > 0),
                channel_id INTEGER NOT NULL CHECK(channel_id > 0),
                message_id INTEGER NOT NULL CHECK(message_id > 0))",
            )
            .execute(&mut *tx)
            .await?;
            let legacy: HashMap<GuildId, LegacyPost> = match tokio::fs::read(path).await {
                Ok(bytes) => serde_json::from_slice(&bytes)?,
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => HashMap::new(),
                Err(error) => return Err(error.into()),
            };
            for (guild, post) in legacy {
                sqlx::query(SAVE)
                    .bind(i64::from(guild))
                    .bind(i64::from(post.channel_id))
                    .bind(i64::from(post.message_id))
                    .execute(&mut *tx)
                    .await?;
            }
        }
        tx.commit().await?;
        Ok(Self {
            db: db.clone(),
            locks: Mutex::default(),
        })
    }

    async fn lock(&self, guild: GuildId) -> OwnedMutexGuard<()> {
        let lock = {
            let mut locks = self.locks.lock().await;
            locks.retain(|_, lock| lock.strong_count() != 0);
            if let Some(lock) = locks.get(&guild).and_then(Weak::upgrade) {
                lock
            } else {
                let lock = Arc::new(Mutex::new(()));
                locks.insert(guild, Arc::downgrade(&lock));
                lock
            }
        };
        lock.lock_owned().await
    }

    async fn saved(&self, guild: GuildId) -> Result<Option<Post>, Error> {
        let row: Option<(i64, i64)> =
            sqlx::query_as("SELECT channel_id, message_id FROM playback_panels WHERE guild_id=?")
                .bind(i64::from(guild))
                .fetch_optional(&self.db)
                .await?;
        Ok(row.map(|(channel, message)| Post {
            channel: ChannelId::new(channel as u64),
            id: MessageId::new(message as u64),
        }))
    }

    async fn remember(&self, guild: GuildId, post: Post) -> Result<(), Error> {
        sqlx::query(SAVE)
            .bind(i64::from(guild))
            .bind(i64::from(post.channel))
            .bind(i64::from(post.id))
            .execute(&self.db)
            .await?;
        Ok(())
    }

    pub async fn forget(&self, guild: GuildId, channel: Option<ChannelId>) -> Result<(), Error> {
        let _guard = self.lock(guild).await;
        sqlx::query(
            "DELETE FROM playback_panels WHERE guild_id=?1 AND (?2 IS NULL OR channel_id=?2)",
        )
        .bind(i64::from(guild))
        .bind(channel.map(i64::from))
        .execute(&self.db)
        .await?;
        Ok(())
    }

    pub async fn progress(
        &self,
        ctx: &Context,
        data: &Data,
        guild: GuildId,
        channel: ChannelId,
        state: Snapshot,
    ) -> Result<(), Error> {
        let _guard = self.lock(guild).await;
        if let Some(post) = self.saved(guild).await?.filter(|p| p.channel == channel) {
            let embed = state.for_guild(ctx, guild);
            data.webhooks.edit(ctx, &post, embed, controls()).await?;
        }
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn show(
        &self,
        ctx: &Context,
        data: &Data,
        guild: GuildId,
        channel: ChannelId,
        state: Snapshot,
        fresh: bool,
        first: Option<Post>,
    ) -> Result<(), Error> {
        let _guard = self.lock(guild).await;
        let previous = self.saved(guild).await?;
        let first = first.filter(|post| previous.is_none_or(|old| old.id != post.id));
        let posts = [previous, first];
        let embed = || state.for_guild(ctx, guild);
        let hooks = &data.webhooks;
        let mut edited = None;
        if !fresh {
            // An edit through our webhook also checks whether the saved message
            // survived a restart. Fall back to the loading post if it didn't.
            for post in posts.into_iter().flatten().filter(|p| p.channel == channel) {
                match hooks.edit(ctx, &post, embed(), controls()).await {
                    Ok(()) => {
                        edited = Some(post);
                        break;
                    }
                    Err(error) => tracing::info!(%guild, %error, "Couldn't edit playback panel"),
                }
            }
        }
        let panel = match edited {
            Some(post) => post,
            None => hooks.send(ctx, channel, embed(), controls()).await?,
        };
        if previous != Some(panel) {
            self.remember(guild, panel).await?;
        }
        // Never discard the last working panel before its replacement is durable.
        for old in posts
            .into_iter()
            .flatten()
            .filter(|post| post.id != panel.id)
        {
            if old.channel != channel && !hooks.in_guild(ctx, old.channel, guild).await {
                tracing::info!(%guild, channel = %old.channel, "Saved playback channel is unavailable in this server");
                continue;
            }
            if let Err(error) = hooks.delete(ctx, &old).await {
                tracing::warn!(%guild, %error, "Couldn't remove obsolete playback message");
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn migration_does_not_resurrect_a_moved_or_forgotten_panel() -> Result<(), Error> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("panels.json");
        tokio::fs::write(
            &path,
            br#"{"1":{"channel_id":11,"message_id":12},"2":{"channel_id":21,"message_id":22}}"#,
        )
        .await?;
        let db = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await?;
        let panels = Panels::open(&db, &path).await?;
        let guild = GuildId::new(1);
        let old = panels.saved(guild).await?.unwrap();
        assert_eq!(old.channel, ChannelId::new(11));
        assert_eq!(old.id, MessageId::new(12));
        let moved = Post {
            channel: ChannelId::new(13),
            id: MessageId::new(14),
        };
        panels.remember(guild, moved).await?;
        panels.forget(guild, Some(old.channel)).await?;
        panels.forget(GuildId::new(2), None).await?;
        let restored = Panels::open(&db, &path).await?;
        assert_eq!(restored.saved(guild).await?, Some(moved));
        assert_eq!(restored.saved(GuildId::new(2)).await?, None);
        restored.forget(guild, Some(moved.channel)).await?;
        let empty = Panels::open(&db, &path).await?;
        assert_eq!(empty.saved(guild).await?, None);
        Ok(())
    }

    #[test]
    fn public_player_only_offers_private_command_help() {
        let rows = serde_json::to_value(controls()).unwrap();
        let buttons = rows
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|row| row["components"].as_array().unwrap())
            .collect::<Vec<_>>();
        let [button] = buttons.as_slice() else {
            panic!("Unexpected public playback controls")
        };
        assert_eq!(button["label"], "Show commands");
        assert_eq!(button["custom_id"], SHOW_COMMANDS);
        let response = serde_json::to_value(crate::command_guide(&HashMap::new())).unwrap();
        assert_eq!(response["data"]["flags"].as_u64().unwrap() & 64, 64);
        let fields = response["data"]["embeds"][0]["fields"].as_array().unwrap();
        assert!(
            fields
                .iter()
                .any(|field| field["value"].as_str().unwrap().contains("/lyrics"))
        );
    }

    #[test]
    fn paused_tracks_keep_their_duration_but_disconnect_hides_stale_tracks() {
        let mut state = Snapshot {
            voice: Some(ChannelId::new(10)),
            title: Some("Track".into()),
            duration: Some(3605),
            elapsed: 1803,
            requester: "Listener".into(),
            paused: true,
            looping: true,
            lyrics: true,
            queued: 3,
            notice: String::new(),
        };
        let paused = serde_json::to_value(state.embed(Some("Lounge"))).unwrap();
        assert_eq!(paused["title"], "Playback · Paused");
        assert_eq!(
            paused["description"],
            "**Track**\nRequested by Listener\n\n`━━━━━━━━━━●──────────`\n`30:03 / 1:00:05`"
        );
        state.paused = false;
        for (total, elapsed, expected) in [
            (Some(60), 0, "●────────────────────`\n`0:00 / 1:00"),
            (Some(60), 62, "━━━━━━━━━━━━━━━━━━━━●`\n`1:00 / 1:00"),
            (None, 15, "LIVE / unknown duration"),
            (Some(0), 0, "LIVE / unknown duration"),
        ] {
            state.duration = total;
            state.elapsed = elapsed;
            let playing = serde_json::to_value(state.embed(None)).unwrap();
            let text = playing["description"].as_str().unwrap();
            println!("{text}");
            assert!(text.contains(expected));
        }
        state.voice = None;
        let disconnected = serde_json::to_value(state.embed(None)).unwrap();
        assert_eq!(disconnected["title"], "Playback · Disconnected");
        assert!(
            !disconnected["description"]
                .as_str()
                .unwrap()
                .contains("Track")
        );
        assert!(disconnected["footer"].is_null());
    }
}

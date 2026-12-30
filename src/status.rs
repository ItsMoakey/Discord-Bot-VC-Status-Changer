use crate::{Context, Data, Error, reply, serenity};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serenity::{ChannelId, ChannelType, GuildId, UserId};
use sqlx::SqlitePool;
use std::{collections::HashMap, env, io, path::Path, sync::Arc};
use tokio::sync::Mutex;

const STATUS_LIMIT: usize = 500;
const FEATURE: &str = "vc_status";

type RecentWrites = HashMap<ChannelId, String>;

pub struct Status {
    custom: Regex,
    guilds: Mutex<HashMap<GuildId, Arc<Mutex<RecentWrites>>>>,
}

impl Status {
    pub fn new() -> Result<Self, Error> {
        // Use Serenity's authenticated, rate-limited HTTP client for status edits.
        Ok(Self {
            custom: Regex::new(r"<a?:([A-Za-z0-9_]+):[0-9]+>")?,
            guilds: Mutex::default(),
        })
    }

    fn looks_like_emoji(&self, text: &str) -> bool {
        !text.is_ascii() || self.custom.find(text).is_some_and(|m| m.as_str() == text)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct LegacyFile {
    legacy: HashMap<i64, String>,
    guilds: HashMap<i64, LegacyGuild>,
}

#[derive(Deserialize)]
struct LegacyGuild {
    #[serde(default)]
    emojis: HashMap<i64, Option<String>>,
    #[serde(default)]
    paused: Vec<i64>,
}

pub async fn init(db: &SqlitePool) -> Result<(), Error> {
    let path = env::var_os("VC_EMOJI_FILE")
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "vc_emojis.json".into());
    init_from(db, Path::new(&path)).await
}

async fn init_from(db: &SqlitePool, path: &Path) -> Result<(), Error> {
    // Table creation and import commit together, including for an empty store.
    let mut tx = db.begin_with("BEGIN IMMEDIATE").await?;
    if sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='vc_emojis')",
    )
    .fetch_one(&mut *tx)
    .await?
    {
        tx.commit().await?;
        return Ok(());
    }
    // Guild 0 holds read-only defaults. A NULL override hides an inherited emoji.
    sqlx::query(
        "CREATE TABLE vc_emojis (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL CHECK(user_id > 0), emoji TEXT,
        PRIMARY KEY(guild_id, user_id))",
    )
    .execute(&mut *tx)
    .await?;
    sqlx::query(
        "CREATE TABLE vc_paused (
        guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL CHECK(channel_id > 0),
        PRIMARY KEY(guild_id, channel_id))",
    )
    .execute(&mut *tx)
    .await?;
    let bytes = match tokio::fs::read(path).await {
        Ok(bytes) => bytes,
        Err(err) if err.kind() == io::ErrorKind::NotFound => {
            tx.commit().await?;
            return Ok(());
        }
        Err(err) => return Err(err.into()),
    };
    let file = serde_json::from_slice::<LegacyFile>(&bytes).or_else(|_| {
        serde_json::from_slice(&bytes).map(|legacy| LegacyFile {
            legacy,
            guilds: HashMap::new(),
        })
    })?;
    for (user, emoji) in file.legacy {
        sqlx::query("INSERT INTO vc_emojis VALUES (0, ?, ?)")
            .bind(user)
            .bind(emoji)
            .execute(&mut *tx)
            .await?;
    }
    for (guild, settings) in file.guilds {
        if guild <= 0 {
            return Err("Invalid VC status guild ID".into());
        }
        for (user, emoji) in settings.emojis {
            sqlx::query("INSERT INTO vc_emojis VALUES (?, ?, ?)")
                .bind(guild)
                .bind(user)
                .bind(emoji)
                .execute(&mut *tx)
                .await?;
        }
        for channel in settings.paused {
            sqlx::query("INSERT INTO vc_paused VALUES (?, ?) ON CONFLICT DO NOTHING")
                .bind(guild)
                .bind(channel)
                .execute(&mut *tx)
                .await?;
        }
    }
    tx.commit().await?;
    Ok(())
}

async fn assignments(db: &SqlitePool, guild: GuildId) -> Result<Vec<(i64, String)>, Error> {
    Ok(sqlx::query_as(
        "SELECT user_id, emoji FROM vc_emojis AS e
        WHERE emoji IS NOT NULL AND emoji != '' AND (guild_id = ?1 OR (guild_id = 0 AND NOT EXISTS (
            SELECT 1 FROM vc_emojis WHERE guild_id = ?1 AND user_id = e.user_id
        ))) ORDER BY user_id",
    )
    .bind(guild.get() as i64)
    .fetch_all(db)
    .await?)
}

async fn set_emoji(
    db: &SqlitePool,
    guild: GuildId,
    user: UserId,
    emoji: Option<&str>,
) -> Result<Option<String>, Error> {
    let mut tx = db.begin_with("BEGIN IMMEDIATE").await?;
    let guild = guild.get() as i64;
    let user = user.get() as i64;
    let default: Option<String> =
        sqlx::query_scalar("SELECT emoji FROM vc_emojis WHERE guild_id=0 AND user_id=?")
            .bind(user)
            .fetch_optional(&mut *tx)
            .await?;
    let local: Option<Option<String>> =
        sqlx::query_scalar("SELECT emoji FROM vc_emojis WHERE guild_id=? AND user_id=?")
            .bind(guild)
            .bind(user)
            .fetch_optional(&mut *tx)
            .await?;
    let previous = local.as_ref().unwrap_or(&default);
    if previous.as_deref() != emoji {
        if default.as_deref() == emoji {
            sqlx::query("DELETE FROM vc_emojis WHERE guild_id=? AND user_id=?")
                .bind(guild)
                .bind(user)
                .execute(&mut *tx)
                .await?;
        } else {
            sqlx::query("INSERT INTO vc_emojis VALUES (?, ?, ?) ON CONFLICT(guild_id, user_id) DO UPDATE SET emoji=excluded.emoji")
                .bind(guild).bind(user).bind(emoji).execute(&mut *tx).await?;
        }
    }
    tx.commit().await?;
    Ok(local.unwrap_or(default))
}

async fn toggle_pause(db: &SqlitePool, guild: GuildId, channel: ChannelId) -> Result<bool, Error> {
    let mut tx = db.begin().await?;
    let paused = sqlx::query("DELETE FROM vc_paused WHERE guild_id=? AND channel_id=?")
        .bind(guild.get() as i64)
        .bind(channel.get() as i64)
        .execute(&mut *tx)
        .await?
        .rows_affected()
        == 0;
    if paused {
        sqlx::query("INSERT INTO vc_paused VALUES (?, ?)")
            .bind(guild.get() as i64)
            .bind(channel.get() as i64)
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;
    Ok(paused)
}

pub async fn update(
    ctx: &serenity::Context,
    data: &Data,
    old: Option<&serenity::VoiceState>,
    new: &serenity::VoiceState,
) -> Result<(), Error> {
    let Some(guild) = new.guild_id else {
        return Ok(());
    };
    let before = old.and_then(|state| state.channel_id);
    if before != new.channel_id {
        sync(ctx, data, guild, Scope::Changed(before, new.channel_id)).await?;
    }
    Ok(())
}

pub async fn refresh(ctx: &serenity::Context, data: &Data, guild: GuildId) -> Result<(), Error> {
    sync(ctx, data, guild, Scope::All).await?;
    Ok(())
}

#[derive(Clone, Copy)]
enum Scope {
    All,
    Changed(Option<ChannelId>, Option<ChannelId>),
    Manual(ChannelId),
}

impl Scope {
    fn includes(self, id: ChannelId) -> bool {
        match self {
            Self::All => true,
            Self::Changed(a, b) => a == Some(id) || b == Some(id),
            Self::Manual(channel) => id == channel,
        }
    }
}

#[derive(Default)]
struct Line {
    text: String,
    units: usize,
}

impl Line {
    fn push(&mut self, emoji: &str) {
        let units = self.units + usize::from(!self.text.is_empty()) + emoji.encode_utf16().count();
        if units <= STATUS_LIMIT {
            if !self.text.is_empty() {
                self.text.push(' ');
            }
            self.text.push_str(emoji);
            self.units = units;
        }
    }
}

#[derive(Serialize)]
struct VoiceStatus<'a> {
    status: &'a str,
}

async fn sync(
    ctx: &serenity::Context,
    data: &Data,
    guild: GuildId,
    scope: Scope,
) -> Result<Option<String>, Error> {
    // Serialize snapshots and PUTs per server, not across unrelated servers.
    let lock = data
        .status
        .guilds
        .lock()
        .await
        .entry(guild)
        .or_default()
        .clone();
    let mut recent = lock.lock().await;
    let enabled = data.enabled(guild, FEATURE).await?;
    if !enabled && !matches!(scope, Scope::All) {
        return Ok(None);
    }
    let manual = matches!(scope, Scope::Manual(_));
    let paused: Vec<i64> = if manual {
        Vec::new()
    } else {
        sqlx::query_scalar("SELECT channel_id FROM vc_paused WHERE guild_id=?")
            .bind(guild.get() as i64)
            .fetch_all(&data.db)
            .await?
    };
    let emojis = if enabled {
        assignments(&data.db, guild).await?
    } else {
        Vec::new()
    };
    let mut edits = Vec::new();
    {
        let Some(server) = ctx.cache.guild(guild) else {
            return Ok(None);
        };
        let mut lines = HashMap::<ChannelId, Line>::new();
        for (user, emoji) in emojis {
            if let Some(channel) = server
                .voice_states
                .get(&UserId::new(user as u64))
                .and_then(|v| v.channel_id)
                && scope.includes(channel)
            {
                lines.entry(channel).or_default().push(&emoji);
            }
        }
        for channel in server.channels.values() {
            let id = channel.id;
            if channel.kind != ChannelType::Voice
                || !scope.includes(id)
                || paused.contains(&(id.get() as i64))
            {
                continue;
            }
            let value = lines.remove(&id).unwrap_or_default().text;
            // A quick leave can arrive before the gateway echoes our previous PUT.
            let pending_change = recent.get(&id).is_some_and(|last| *last != value);
            if manual || pending_change || channel.status.as_deref().unwrap_or_default() != value {
                edits.push((id, value));
            } else {
                recent.remove(&id);
            }
        }
    }
    let mut label = None;
    let mut failed = false;
    for (id, value) in edits {
        if let Err(error) = ctx
            .http
            .edit_voice_status(id, &VoiceStatus { status: &value }, None)
            .await
        {
            tracing::warn!(%guild, channel = %id, %error, "Could not edit voice status");
            failed = true;
            continue;
        }
        if manual {
            label = Some(if value.is_empty() {
                "(cleared)".into()
            } else if let Some(captures) = data.status.custom.captures(&value) {
                format!(":{}:", &captures[1])
            } else {
                value.clone()
            });
        }
        recent.insert(id, value);
    }
    if failed {
        return Err("Some voice channel statuses could not be updated".into());
    }
    Ok(label)
}

pub fn commands() -> Vec<poise::Command<Data, Error>> {
    vec![vcadd(), vcdelete(), vclist(), vcstatus(), vctoggle()]
}

async fn enabled_guild(ctx: Context<'_>) -> Result<Option<GuildId>, Error> {
    let guild = ctx.guild_id().ok_or("VC commands require a server")?;
    if ctx.data().enabled(guild, FEATURE).await? {
        return Ok(Some(guild));
    }
    reply(ctx, "Voice channel statuses are disabled for this server. A member with Manage Server can enable them with `/toggle`.").await?;
    Ok(None)
}

async fn can_edit(ctx: Context<'_>, user: Option<UserId>) -> bool {
    user == Some(ctx.author().id)
        || ctx
            .author_member()
            .await
            .and_then(|m| m.permissions)
            .is_some_and(|p| p.manage_channels() || p.administrator())
}

fn voice(ctx: Context<'_>, user: UserId) -> Option<ChannelId> {
    ctx.guild()?.voice_states.get(&user)?.channel_id
}

async fn saved(
    ctx: Context<'_>,
    guild: GuildId,
    channel: Option<ChannelId>,
    mut message: String,
) -> Result<(), Error> {
    if let Some(id) = channel
        && let Err(error) = sync(
            ctx.serenity_context(),
            ctx.data(),
            guild,
            Scope::Changed(None, Some(id)),
        )
        .await
    {
        tracing::warn!(%error, channel = %id, "Saved VC settings but refresh failed");
        message.push_str("\nSaved, but I couldn't refresh the voice channel status.");
    }
    reply(ctx, message).await
}

/// Give yourself or another member a VC emoji.
#[poise::command(slash_command, guild_only)]
async fn vcadd(
    ctx: Context<'_>,
    #[description = "Who to assign the emoji to"] user: serenity::Member,
    #[description = "A server emoji or Unicode emoji"]
    #[max_length = 500]
    emoji: String,
) -> Result<(), Error> {
    let Some(guild) = enabled_guild(ctx).await? else {
        return Ok(());
    };
    let id = user.user.id;
    if !can_edit(ctx, Some(id)).await {
        return reply(
            ctx,
            "You can only set your own emoji. Setting others' requires **Manage Channels**.",
        )
        .await;
    }
    let emoji = emoji.trim();
    if !ctx.data().status.looks_like_emoji(emoji) || emoji.encode_utf16().count() > STATUS_LIMIT {
        return reply(ctx, "Use a server emoji or Unicode emoji.").await;
    }
    ctx.defer_ephemeral().await?;
    let previous = set_emoji(&ctx.data().db, guild, id, Some(emoji)).await?;
    let channel = if previous.as_deref() != Some(emoji) {
        voice(ctx, id)
    } else {
        None
    };
    saved(ctx, guild, channel, format!("<@{id}> → {emoji}")).await
}

/// Remove your VC emoji or another member's.
#[poise::command(slash_command, guild_only)]
async fn vcdelete(
    ctx: Context<'_>,
    #[description = "Who to remove"] user: serenity::Member,
) -> Result<(), Error> {
    let Some(guild) = enabled_guild(ctx).await? else {
        return Ok(());
    };
    let id = user.user.id;
    if !can_edit(ctx, Some(id)).await {
        return reply(
            ctx,
            "You can only remove your own emoji. Removing others' requires **Manage Channels**.",
        )
        .await;
    }
    ctx.defer_ephemeral().await?;
    let Some(removed) = set_emoji(&ctx.data().db, guild, id, None).await? else {
        return reply(ctx, format!("<@{id}> doesn't have an emoji assigned.")).await;
    };
    saved(
        ctx,
        guild,
        voice(ctx, id),
        format!("Removed {removed} from <@{id}>."),
    )
    .await
}

/// See VC emoji assignments in your current channel, or the whole server if you're not in voice.
#[poise::command(slash_command, guild_only)]
async fn vclist(ctx: Context<'_>) -> Result<(), Error> {
    let Some(guild) = enabled_guild(ctx).await? else {
        return Ok(());
    };
    let emojis = assignments(&ctx.data().db, guild).await?;
    if emojis.is_empty() {
        return reply(ctx, "No emojis set. Use `/vcadd` to add one.").await;
    }
    let channel = voice(ctx, ctx.author().id);
    let mut pages = Vec::new();
    {
        let server = ctx.guild().ok_or("Server cache unavailable")?;
        let mut page = match channel {
            Some(id) => format!("**Emojis in <#{id}>:**"),
            None => "**VC emoji assignments:**".to_owned(),
        };
        let mut units = page.len();
        let mut any = false;
        for (user, emoji) in emojis {
            let uid = UserId::new(user as u64);
            let visible = match channel {
                Some(id) => server.voice_states.get(&uid).and_then(|v| v.channel_id) == Some(id),
                None => server.members.contains_key(&uid),
            };
            if !visible {
                continue;
            }
            let line = format!("\n{emoji}  <@{user}>");
            let len = line.encode_utf16().count();
            if units + len > 2000 {
                pages.push(std::mem::take(&mut page));
                units = 0;
            }
            page.push_str(&line);
            units += len;
            any = true;
        }
        if any {
            pages.push(page);
        }
    }
    if pages.is_empty() {
        let message = match channel {
            Some(id) => format!("Nobody in <#{id}> has an emoji assigned yet."),
            None => "No assignments for anyone currently in this server.".to_owned(),
        };
        return reply(ctx, message).await;
    }
    for page in pages {
        reply(ctx, page).await?;
    }
    Ok(())
}

/// Manually refresh a voice channel's status, even if automatic updates are paused.
#[poise::command(
    slash_command,
    guild_only,
    default_member_permissions = "MANAGE_CHANNELS"
)]
async fn vcstatus(
    ctx: Context<'_>,
    #[description = "The voice channel to refresh"]
    #[channel_types("Voice")]
    channel: serenity::GuildChannel,
) -> Result<(), Error> {
    let Some(guild) = enabled_guild(ctx).await? else {
        return Ok(());
    };
    if !can_edit(ctx, None).await {
        return reply(
            ctx,
            "You need Manage Channels to refresh a voice channel's status.",
        )
        .await;
    }
    ctx.defer_ephemeral().await?;
    let label = sync(
        ctx.serenity_context(),
        ctx.data(),
        guild,
        Scope::Manual(channel.id),
    )
    .await;
    match label {
        Ok(Some(label)) => reply(ctx, format!("**{}**: {label}", channel.name)).await,
        _ => reply(ctx, format!("Couldn't update **{}**.", channel.name)).await,
    }
}

/// Pause or resume automatic status updates in your current voice channel.
#[poise::command(
    slash_command,
    guild_only,
    default_member_permissions = "MANAGE_CHANNELS"
)]
async fn vctoggle(ctx: Context<'_>) -> Result<(), Error> {
    let Some(guild) = enabled_guild(ctx).await? else {
        return Ok(());
    };
    if !can_edit(ctx, None).await {
        return reply(
            ctx,
            "You need Manage Channels to pause or resume voice channel statuses.",
        )
        .await;
    }
    let channel = voice(ctx, ctx.author().id).filter(|id| {
        ctx.guild().is_some_and(|g| {
            g.channels
                .get(id)
                .is_some_and(|c| c.kind == ChannelType::Voice)
        })
    });
    let Some(id) = channel else {
        return reply(
            ctx,
            "You need to be in a regular voice channel to use this.",
        )
        .await;
    };
    ctx.defer_ephemeral().await?;
    if toggle_pause(&ctx.data().db, guild, id).await? {
        reply(ctx, format!("Paused <#{id}>.")).await
    } else {
        saved(ctx, guild, Some(id), format!("Resumed <#{id}>.")).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn legacy_deletions_and_pauses_stay_local_across_restart() -> Result<(), Error> {
        let db = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await?;
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("vc.json");
        tokio::fs::write(
            &path,
            r#"{"legacy":{"2":"<:star:7>"},"guilds":{"10":{"emojis":{"2":null},"paused":[5]}}}"#,
        )
        .await?;
        init_from(&db, &path).await?;
        let guild = GuildId::new(10);
        let other = GuildId::new(11);
        let user = UserId::new(2);
        assert!(assignments(&db, guild).await?.is_empty());
        assert_eq!(
            assignments(&db, other).await?,
            [(2, "<:star:7>".to_string())]
        );
        assert!(!toggle_pause(&db, guild, ChannelId::new(5)).await?);
        assert_eq!(set_emoji(&db, guild, user, Some("<:star:7>")).await?, None);
        assert_eq!(
            set_emoji(&db, other, user, None).await?.as_deref(),
            Some("<:star:7>")
        );
        init_from(&db, &path).await?;
        assert!(assignments(&db, other).await?.is_empty());
        assert_eq!(
            assignments(&db, guild).await?,
            [(2, "<:star:7>".to_string())]
        );
        assert!(toggle_pause(&db, guild, ChannelId::new(5)).await?);
        Ok(())
    }

    #[tokio::test]
    async fn failed_import_can_be_retried_with_flat_file() -> Result<(), Error> {
        let db = sqlx::sqlite::SqlitePoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await?;
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("vc.json");
        tokio::fs::write(&path, r#"{"legacy":{"2":"<:star:7>"},"guilds":{"0":{}}}"#).await?;
        assert!(init_from(&db, &path).await.is_err());
        tokio::fs::write(&path, r#"{"3":"<a:wave:8>"}"#).await?;
        init_from(&db, &path).await?;
        assert_eq!(
            assignments(&db, GuildId::new(10)).await?,
            [(3, "<a:wave:8>".to_string())]
        );
        Ok(())
    }

    #[test]
    fn status_never_splits_a_custom_emoji_at_the_limit() {
        let mut line = Line::default();
        let first = "x".repeat(STATUS_LIMIT - 3);
        line.push(&first);
        line.push("<a:wave:8>");
        assert_eq!(line.text, first);
    }
}

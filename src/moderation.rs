use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;
use std::sync::LazyLock;

use regex::Regex;
use serenity::{GuildId, Member, Message, MessageType, UserId};
use sqlx::SqlitePool;
use tokio::sync::Mutex;

use crate::{Context, Data, Error, reply, serenity};

const MAX_SECONDS: i64 = 21_600;
const SAVE_LIMIT: &str = "INSERT INTO slowmode (guild_id, user_id, seconds) VALUES (?, ?, ?)
    ON CONFLICT (guild_id, user_id) DO UPDATE SET seconds = excluded.seconds";

#[derive(Default)]
struct Limit {
    seconds: i64,
    self_test: bool,
    last_sent_us: Option<i64>,
}

impl Limit {
    fn blocked(&mut self, sent_us: i64) -> bool {
        if self
            .last_sent_us
            .is_some_and(|last| sent_us - last < self.seconds * 1_000_000)
        {
            return true;
        }
        self.last_sent_us = Some(sent_us);
        false
    }
}

type Limits = HashMap<(GuildId, UserId), Limit>;

pub struct Moderation {
    guilds: BTreeMap<GuildId, bool>,
    limits: Mutex<Limits>,
    embed_domain: String,
}

async fn read_settings<T: serde::de::DeserializeOwned + Default>(path: &Path) -> Result<T, Error> {
    match tokio::fs::read(path).await {
        Ok(bytes) => Ok(serde_json::from_slice(&bytes)?),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(T::default()),
        Err(e) => Err(e.into()),
    }
}

async fn load_limits(db: &SqlitePool, path: &Path) -> Result<Limits, Error> {
    // Creation and import commit together. An empty table after /unslowmode is still migrated.
    let mut tx = db.begin().await?;
    let migrated: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'slowmode')",
    )
    .fetch_one(&mut *tx)
    .await?;
    if !migrated {
        let legacy: HashMap<GuildId, HashMap<UserId, i64>> = read_settings(path).await?;
        sqlx::query(
            "CREATE TABLE slowmode (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                seconds INTEGER NOT NULL CHECK (seconds BETWEEN 1 AND 21600),
                PRIMARY KEY (guild_id, user_id))",
        )
        .execute(&mut *tx)
        .await?;
        for (guild, members) in legacy {
            for (user, seconds) in members {
                sqlx::query(SAVE_LIMIT)
                    .bind(i64::from(guild))
                    .bind(i64::from(user))
                    .bind(seconds)
                    .execute(&mut *tx)
                    .await?;
            }
        }
    }
    tx.commit().await?;
    let rows =
        sqlx::query_as::<_, (i64, i64, i64)>("SELECT guild_id, user_id, seconds FROM slowmode")
            .fetch_all(db)
            .await?;
    Ok(rows
        .into_iter()
        .map(|(guild, user, seconds)| {
            (
                (GuildId::new(guild as u64), UserId::new(user as u64)),
                Limit {
                    seconds,
                    ..Limit::default()
                },
            )
        })
        .collect())
}

impl Moderation {
    pub async fn new(db: &SqlitePool) -> Result<Self, Error> {
        let guilds = read_settings(Path::new("slowmode_guilds.json")).await?;
        let path = std::env::var_os("SLOWMODE_FILE")
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "slowmode.json".into());
        let limits = Mutex::new(load_limits(db, Path::new(&path)).await?);
        let embed_domain = std::env::var("EMBED_DOMAIN")
            .ok()
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| "fxinstagram.com".into());
        Ok(Self {
            guilds,
            limits,
            embed_domain,
        })
    }

    pub fn guilds(&self) -> Vec<GuildId> {
        self.guilds
            .iter()
            .filter_map(|(&id, &on)| on.then_some(id))
            .collect()
    }

    pub fn disabled_guilds(&self) -> Vec<GuildId> {
        self.guilds
            .iter()
            .filter_map(|(&id, &on)| (!on).then_some(id))
            .collect()
    }

    pub fn commands(&self) -> Vec<poise::Command<Data, Error>> {
        vec![slowmode(), unslowmode()]
    }

    fn enabled(&self, guild: GuildId) -> bool {
        self.guilds.get(&guild) == Some(&true)
    }

    async fn change(
        &self,
        db: &SqlitePool,
        key: (GuildId, UserId),
        seconds: Option<i64>,
        self_test: bool,
    ) -> Result<bool, Error> {
        let (guild, user) = key;
        // Serialize changes with the check and timestamp update. Never publish an unsaved limit.
        let mut limits = self.limits.lock().await;
        let assigned = limits.get(&key).is_some_and(|limit| !limit.self_test);
        if self_test && assigned {
            return Ok(false);
        }
        if !self_test && let Some(seconds) = seconds {
            sqlx::query(SAVE_LIMIT)
                .bind(i64::from(guild))
                .bind(i64::from(user))
                .bind(seconds)
                .execute(db)
                .await?;
        } else if !self_test {
            if !assigned {
                return Ok(false);
            }
            sqlx::query("DELETE FROM slowmode WHERE guild_id = ? AND user_id = ?")
                .bind(i64::from(guild))
                .bind(i64::from(user))
                .execute(db)
                .await?;
        }
        if let Some(seconds) = seconds {
            let limit = limits.entry(key).or_default();
            limit.seconds = seconds;
            limit.self_test = self_test;
        } else {
            limits.remove(&key);
        }
        Ok(true)
    }

    async fn blocked(&self, ctx: &serenity::Context, guild_id: GuildId, msg: &Message) -> bool {
        if !self.enabled(guild_id)
            || !matches!(msg.kind, MessageType::Regular | MessageType::InlineReply)
        {
            return false;
        }
        let mut limits = self.limits.lock().await;
        let Some(limit) = limits.get_mut(&(guild_id, msg.author.id)) else {
            return false;
        };
        if !limit.self_test {
            let Some(guild) = ctx.cache.guild(guild_id) else {
                return false;
            };
            let permissions = if let Some(member) = msg.member.as_deref() {
                guild.partial_member_permissions(msg.author.id, member)
            } else if let Some(member) = guild.members.get(&msg.author.id) {
                guild.member_permissions(member)
            } else {
                return false;
            };
            if msg.author.id == guild.owner_id || permissions.administrator() {
                return false;
            }
        }
        limit.blocked(msg.timestamp.timestamp_micros())
    }
}

fn denied(
    guild: &serenity::Guild,
    actor: &Member,
    target: &Member,
    seconds: Option<i64>,
) -> Option<&'static str> {
    if !guild.member_permissions(actor).moderate_members() {
        return Some("You need Timeout Members to manage slowmode.");
    }
    if target.guild_id != guild.id || target.user.bot {
        return Some("Choose a member of this server, not a bot.");
    }
    if seconds.is_some_and(|s| !(1..=MAX_SECONDS).contains(&s)) {
        return Some("Choose a cooldown between 1 and 21600 seconds.");
    }
    if target.user.id == actor.user.id {
        return None;
    }
    if target.roles.iter().any(|id| !guild.roles.contains_key(id)) {
        return Some("I couldn't verify this member's roles. Try again shortly.");
    }
    if target.user.id == guild.owner_id
        || (actor.user.id != guild.owner_id
            && guild.member_highest_role(actor) <= guild.member_highest_role(target))
    {
        return Some("You can't manage slowmode for the owner or someone at or above your role.");
    }
    if seconds.is_some() && guild.member_permissions(target).administrator() {
        return Some("Administrators can't be placed in slowmode.");
    }
    None
}

async fn configure(ctx: Context<'_>, target: Member, seconds: Option<i64>) -> Result<(), Error> {
    let data = ctx.data();
    let Some(guild_id) = ctx
        .guild_id()
        .filter(|&guild| data.moderation.enabled(guild))
    else {
        return reply(ctx, "Selective slowmode isn't enabled in this server.").await;
    };
    let poise::Context::Application(app) = ctx else {
        return Ok(());
    };
    let actor = app
        .interaction
        .member
        .as_deref()
        .ok_or("Missing command member")?;
    let reason = {
        let guild = ctx
            .guild()
            .ok_or("Missing guild for slowmode permissions")?;
        denied(&guild, actor, &target, seconds)
    };
    if let Some(reason) = reason {
        return reply(ctx, reason).await;
    }
    ctx.defer_ephemeral().await?;
    let user = target.user.id;
    let self_test = user == actor.user.id;
    let changed = data
        .moderation
        .change(&data.db, (guild_id, user), seconds, self_test)
        .await?;
    let mut text = match (changed, self_test, seconds) {
        (false, true, _) => "You can't change a moderator-assigned cooldown on yourself.".into(),
        (false, false, _) => format!("<@{user}> isn't in slowmode."),
        (true, true, None) => "Self-test slowmode is off.".into(),
        (true, true, Some(seconds)) => {
            format!("Self-test: one message every {seconds}s until `/unslowmode` or restart.")
        }
        (true, false, None) => format!("Removed slowmode for <@{user}>."),
        (true, false, Some(seconds)) => {
            format!("<@{user}> can now send one message every {seconds}s across this server.")
        }
    };
    if changed
        && seconds.is_some()
        && !app
            .interaction
            .app_permissions
            .is_some_and(|p| p.manage_messages())
    {
        text.push_str(" I need Manage Messages to enforce it in this channel.");
    }
    reply(ctx, text).await
}

/// Set a member's message cooldown across this server.
#[poise::command(
    slash_command,
    guild_only,
    default_member_permissions = "MODERATE_MEMBERS"
)]
async fn slowmode(
    ctx: Context<'_>,
    #[description = "Member to slow down"] name: Member,
    #[description = "Seconds between messages (1 to 21600)"]
    #[min = 1]
    #[max = 21600]
    timeinseconds: i64,
) -> Result<(), Error> {
    configure(ctx, name, Some(timeinseconds)).await
}

/// Remove a member's server-wide message cooldown.
#[poise::command(
    slash_command,
    guild_only,
    default_member_permissions = "MODERATE_MEMBERS"
)]
async fn unslowmode(
    ctx: Context<'_>,
    #[description = "Member to remove from slowmode"] name: Member,
) -> Result<(), Error> {
    configure(ctx, name, None).await
}

fn instagram_embeds(text: &str, domain: &str) -> String {
    static LINK: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"(?i-u)https?://(?:www\.)?instagram\.com/",
            r"((?:[a-z0-9_.]+/)?(?:p|reels?|tv|share(?:/p|/reel)?)/[a-z0-9_-]+)/?"
        ))
        .unwrap()
    });
    let mut seen = HashSet::new();
    let mut links = String::new();
    for capture in LINK.captures_iter(text) {
        let start = capture.get(0).unwrap().start();
        let path = capture.get(1).unwrap().as_str();
        if text[..start].ends_with('<') || !seen.insert(path) {
            continue;
        }
        if !links.is_empty() {
            links.push('\n');
        }
        links.push_str("https://");
        links.push_str(domain);
        links.push('/');
        links.push_str(path);
        links.push('/');
    }
    links
}

pub async fn message(ctx: &serenity::Context, data: &Data, msg: &Message) -> Result<(), Error> {
    let Some(guild) = msg.guild_id else {
        return Ok(());
    };
    if msg.author.bot || msg.webhook_id.is_some() {
        return Ok(());
    }
    if data.moderation.blocked(ctx, guild, msg).await {
        if let Err(error) = msg.delete(&ctx.http).await {
            let status = match &error {
                serenity::Error::Http(e) => e.status_code().map(|s| s.as_u16()),
                _ => None,
            };
            if status != Some(404) {
                tracing::warn!(%guild, channel = %msg.channel_id, ?status, "Slowmode deletion failed");
            }
        }
        return Ok(());
    }
    if !msg.content.contains("://") {
        return Ok(());
    }
    let links = instagram_embeds(&msg.content, &data.moderation.embed_domain);
    if !links.is_empty() && data.enabled(guild, "instagram").await? {
        crate::webhooks::raw(ctx, data, msg.channel_id, links).await?;
        // Suppression requires Manage Messages. A failed edit doesn't invalidate the relay.
        let _ = msg
            .channel_id
            .edit_message(
                &ctx.http,
                msg.id,
                serenity::EditMessage::new().suppress_embeds(true),
            )
            .await;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejected_messages_do_not_extend_cooldown() {
        let mut limit = Limit {
            seconds: 2,
            ..Limit::default()
        };
        assert!(!limit.blocked(999_999));
        assert!(limit.blocked(1_000_000));
        assert!(limit.blocked(2_999_998));
        assert!(!limit.blocked(2_999_999));
    }

    #[test]
    fn embeds_skip_suppressed_links_and_deduplicate_without_tracking() {
        let links = instagram_embeds(
            concat!(
                "<https://instagram.com/p/ignore/> https://www.instagram.com/Some.Name/reels/A-b_2/?igsh=abc ",
                "HTTP://INSTAGRAM.COM/share/reel/XYZ https://instagram.com/Some.Name/reels/A-b_2 ",
                "https://instagram.com/tv/third https://instagram.com/user/"
            ),
            "proxy.test",
        );
        assert_eq!(
            links,
            "https://proxy.test/Some.Name/reels/A-b_2/\nhttps://proxy.test/share/reel/XYZ/\nhttps://proxy.test/tv/third/"
        );
    }

    #[tokio::test]
    async fn removed_assignments_stay_removed_after_restart() -> Result<(), Error> {
        let dir = tempfile::tempdir()?;
        let file = dir.path().join("slowmode.json");
        tokio::fs::write(&file, r#"{"1":{"2":30}}"#).await?;
        let db = SqlitePool::connect("sqlite::memory:").await?;
        let moderation = Moderation {
            guilds: BTreeMap::new(),
            limits: Mutex::new(load_limits(&db, &file).await?),
            embed_domain: String::new(),
        };
        let key = (GuildId::new(1), UserId::new(2));
        moderation.change(&db, key, None, true).await?;
        assert_eq!(moderation.limits.lock().await[&key].seconds, 30);
        moderation.change(&db, key, None, false).await?;
        moderation.change(&db, key, Some(2), true).await?;
        assert!(load_limits(&db, &file).await?.is_empty());
        Ok(())
    }
}

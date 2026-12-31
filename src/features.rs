use crate::{BotCommand, Context, Data, Error, reply, serenity::*, setting, status};
use sqlx::SqlitePool;
use std::{collections::HashMap, io::ErrorKind};

#[derive(Clone, Copy)]
enum Feature {
    Voice,
    Instagram,
    Music,
    Karaoke,
    Join,
}
const ALL: [Feature; 5] = [
    Feature::Voice,
    Feature::Instagram,
    Feature::Music,
    Feature::Karaoke,
    Feature::Join,
];
impl Feature {
    fn key(self) -> &'static str {
        match self {
            Self::Voice => "vc_status",
            Self::Instagram => "instagram",
            Self::Music => "music",
            Self::Karaoke => "karaoke",
            Self::Join => "join_sound",
        }
    }
    fn label(self) -> &'static str {
        match self {
            Self::Voice => "Voice channel statuses",
            Self::Instagram => "Instagram embeds",
            Self::Music => "Music",
            Self::Karaoke => "Karaoke",
            Self::Join => "Join sound",
        }
    }
}

// Keep the Python command's string keys, including while Discord clients
// still have the previous command definition cached.
#[poise::async_trait]
impl poise::SlashArgument for Feature {
    fn create(option: CreateCommandOption) -> CreateCommandOption {
        ALL.into_iter()
            .fold(option.kind(CommandOptionType::String), |option, feature| {
                option.add_string_choice(feature.label(), feature.key())
            })
    }

    async fn extract(
        _: &crate::serenity::Context,
        _: &CommandInteraction,
        value: &ResolvedValue<'_>,
    ) -> Result<Self, poise::SlashArgError> {
        ALL.into_iter()
            .find(|feature| matches!(value, ResolvedValue::String(key) if feature.key() == *key))
            .ok_or_else(|| poise::SlashArgError::new_command_structure_mismatch("Unknown feature"))
    }
}

pub fn commands() -> Vec<BotCommand> {
    vec![features(), toggle(), joinsound()]
}

type Settings = HashMap<String, HashMap<String, bool>>;
async fn read(key: &str, default: &str) -> Result<Option<Vec<u8>>, Error> {
    match tokio::fs::read(setting(key).unwrap_or_else(|| default.into())).await {
        Ok(bytes) => Ok(Some(bytes)),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}
async fn legacy() -> Result<Settings, Error> {
    if let Some(bytes) = read("FEATURE_SETTINGS_FILE", "feature_settings.json").await? {
        return Ok(serde_json::from_slice(&bytes)?);
    }
    let Some(bytes) = read("JOIN_SOUND_SETTINGS_FILE", "join_sound_settings.json").await? else {
        return Ok(Settings::new());
    };
    let old: HashMap<String, bool> = serde_json::from_slice(&bytes)?;
    Ok(old
        .into_iter()
        .map(|(guild, on)| (guild, HashMap::from([("join_sound".into(), on)])))
        .collect())
}
pub async fn init(db: &SqlitePool) -> Result<(), Error> {
    let mut tx = db.begin().await?;
    let exists: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='features')",
    )
    .fetch_one(&mut *tx)
    .await?;
    if !exists {
        sqlx::query("CREATE TABLE features(guild INTEGER NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL, PRIMARY KEY(guild,name))").execute(&mut *tx).await?;
        for (guild, values) in legacy().await? {
            let id = guild.parse::<i64>()?;
            for (name, on) in values {
                if !ALL.iter().any(|f| f.key() == name) {
                    return Err("Unknown feature in feature settings".into());
                }
                sqlx::query("INSERT INTO features VALUES(?,?,?)")
                    .bind(id)
                    .bind(name)
                    .bind(on)
                    .execute(&mut *tx)
                    .await?;
            }
        }
    }
    tx.commit().await?;
    Ok(())
}

pub async fn enabled(db: &SqlitePool, guild: GuildId, key: &str) -> Result<bool, Error> {
    Ok(
        sqlx::query_scalar("SELECT enabled FROM features WHERE guild=? AND name=?")
            .bind(guild.get() as i64)
            .bind(key)
            .fetch_optional(db)
            .await?
            .unwrap_or(true),
    )
}
async fn save(
    db: &SqlitePool,
    guild: GuildId,
    key: &str,
    requested: Option<bool>,
) -> Result<bool, Error> {
    Ok(sqlx::query_scalar("INSERT INTO features VALUES(?1,?2,COALESCE(?3,0)) ON CONFLICT(guild,name) DO UPDATE SET enabled=COALESCE(?3,NOT features.enabled) RETURNING enabled")
        .bind(guild.get() as i64).bind(key).bind(requested).fetch_one(db).await?)
}
fn label(on: bool) -> &'static str {
    if on { "On" } else { "Off" }
}
async fn change(
    ctx: &crate::serenity::Context,
    data: &Data,
    guild: GuildId,
    feature: Feature,
    value: Option<bool>,
) -> Result<String, Error> {
    let key = feature.key();
    let on = save(&data.db, guild, key, value).await?;
    let mut message = format!(
        "{} is now **{}** for this server.",
        feature.label(),
        label(on)
    );
    match feature {
        Feature::Voice => {
            if let Err(e) = status::refresh(ctx, data, guild).await {
                tracing::warn!(%e,"Status refresh failed");
                message.push_str(" Couldn't update every channel. Check my permissions.");
            }
        }
        Feature::Music | Feature::Karaoke if !on => {
            data.player.disable(ctx, data, guild, key).await
        }
        Feature::Join if on && !data.player.join_file.is_file() => {
            message.push_str(" The configured join sound file is missing.")
        }
        _ => {}
    }
    Ok(message)
}

async fn panel(
    data: &Data,
    guild: GuildId,
    can_manage: bool,
) -> Result<(CreateEmbed, Vec<CreateActionRow>), Error> {
    let mut embed = CreateEmbed::new()
        .title("Server features")
        .footer(CreateEmbedFooter::new(
            "Manage Server is required to change settings.",
        ));
    let mut buttons = vec![];
    let settings: HashMap<String, bool> =
        sqlx::query_as("SELECT name,enabled FROM features WHERE guild=?")
            .bind(guild.get() as i64)
            .fetch_all(&data.db)
            .await?
            .into_iter()
            .collect();
    for f in ALL {
        let on = settings.get(f.key()).copied().unwrap_or(true);
        embed = embed.field(f.label(), label(on), true);
        if can_manage {
            buttons.push(
                CreateButton::new(format!("feature:{}", f.key()))
                    .label(format!("{}: {}", f.label(), label(on)))
                    .style(if on {
                        ButtonStyle::Success
                    } else {
                        ButtonStyle::Secondary
                    }),
            );
        }
    }
    let rows = if buttons.is_empty() {
        vec![]
    } else {
        vec![CreateActionRow::Buttons(buttons)]
    };
    Ok((embed, rows))
}

/// View this server's features and manage their settings.
#[poise::command(slash_command, guild_only)]
async fn features(ctx: Context<'_>) -> Result<(), Error> {
    let manage = ctx
        .author_member()
        .await
        .and_then(|m| m.permissions)
        .is_some_and(|p| p.manage_guild());
    let (embed, rows) = panel(ctx.data(), ctx.guild_id().unwrap(), manage).await?;
    crate::acknowledge(
        ctx,
        ctx.send(
            poise::CreateReply::default()
                .ephemeral(true)
                .embed(embed)
                .components(rows),
        ),
    )
    .await?;
    Ok(())
}

/// Change one feature for this server.
#[poise::command(
    slash_command,
    guild_only,
    required_permissions = "MANAGE_GUILD",
    default_member_permissions = "MANAGE_GUILD"
)]
async fn toggle(
    ctx: Context<'_>,
    #[description = "Feature to change"] system: Feature,
    #[description = "Set on or off, or omit to toggle"] enabled: Option<bool>,
) -> Result<(), Error> {
    crate::defer(ctx).await?;
    reply(
        ctx,
        change(
            ctx.serenity_context(),
            ctx.data(),
            ctx.guild_id().unwrap(),
            system,
            enabled,
        )
        .await?,
    )
    .await
}

/// Toggle the arrival sound for this server.
#[poise::command(
    slash_command,
    guild_only,
    required_permissions = "MANAGE_CHANNELS",
    default_member_permissions = "MANAGE_CHANNELS"
)]
async fn joinsound(
    ctx: Context<'_>,
    #[description = "Set on or off, or omit to toggle"] enabled: Option<bool>,
) -> Result<(), Error> {
    reply(
        ctx,
        change(
            ctx.serenity_context(),
            ctx.data(),
            ctx.guild_id().unwrap(),
            Feature::Join,
            enabled,
        )
        .await?,
    )
    .await
}

pub async fn button(
    ctx: &crate::serenity::Context,
    data: &Data,
    button: &ComponentInteraction,
    key: &str,
) -> Result<(), Error> {
    let Some(guild) = button.guild_id else {
        return Ok(());
    };
    if !button
        .member
        .as_ref()
        .and_then(|m| m.permissions)
        .is_some_and(|p| p.manage_guild())
    {
        button
            .create_response(
                ctx,
                CreateInteractionResponse::Message(
                    CreateInteractionResponseMessage::new()
                        .ephemeral(true)
                        .content("You need Manage Server to change these settings."),
                ),
            )
            .await?;
        return Ok(());
    }
    let Some(feature) = ALL.into_iter().find(|f| f.key() == key) else {
        return Ok(());
    };
    button.defer(ctx).await?;
    let result = change(ctx, data, guild, feature, None).await;
    let (embed, rows) = panel(data, guild, true).await?;
    button
        .edit_response(
            ctx,
            EditInteractionResponse::new().embed(embed).components(rows),
        )
        .await?;
    let text = result
        .as_ref()
        .map_or("Couldn't save that setting.", String::as_str);
    button
        .create_followup(
            ctx,
            CreateInteractionResponseFollowup::new()
                .content(text)
                .ephemeral(true),
        )
        .await?;
    result.map(|_| ())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn toggling_an_unset_feature_and_reopening_does_not_reset_other_servers()
    -> Result<(), Error> {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("bot.sqlite3");
        let path = path.to_str().unwrap();
        let db = crate::database(path).await?;
        init(&db).await?;
        let id = GuildId::new(11);
        assert!(!save(&db, id, "music", None).await?);
        db.close().await;
        let db = crate::database(path).await?;
        init(&db).await?;
        assert!(!enabled(&db, id, "music").await?);
        assert!(enabled(&db, GuildId::new(12), "music").await?);
        assert!(enabled(&db, id, "karaoke").await?);
        assert!(save(&db, id, "music", None).await?);
        Ok(())
    }
}

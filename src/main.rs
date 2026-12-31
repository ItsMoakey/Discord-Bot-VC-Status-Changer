mod features;
mod lyrics;
mod media;
mod moderation;
mod music;
mod panels;
mod player;
mod queue_store;
mod status;
mod webhooks;

use poise::serenity_prelude as serenity;
use serenity::{Command, FullEvent, GatewayIntents, GuildId, Interaction};
use songbird::SerenityInit;
use sqlx::sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions};
use std::{collections::HashMap, env, ops::Deref, sync::Arc, time::Duration};
use tracing::{info, warn};

type Error = Box<dyn std::error::Error + Send + Sync>;
type Context<'a> = poise::Context<'a, Data, Error>;
type BotCommand = poise::Command<Data, Error>;

#[derive(Clone)]
struct Data(Arc<Inner>);
impl Deref for Data {
    type Target = Inner;
    fn deref(&self) -> &Inner {
        &self.0
    }
}

struct Inner {
    db: sqlx::SqlitePool,
    dev: Option<GuildId>,
    commands: HashMap<String, serenity::CommandId>,
    status: status::Status,
    moderation: moderation::Moderation,
    webhooks: webhooks::Webhooks,
    panels: panels::Panels,
    media: media::Media,
    lyrics: lyrics::Lyrics,
    player: player::Player,
}

fn setting(key: &str) -> Option<String> {
    env::var(key).ok().filter(|s| !s.trim().is_empty())
}

impl Data {
    fn accepts(&self, guild: GuildId) -> bool {
        self.dev.is_none_or(|id| id == guild)
    }
    async fn enabled(&self, guild: GuildId, key: &str) -> Result<bool, Error> {
        features::enabled(&self.db, guild, key).await
    }
}

struct CommandClock {
    started: std::time::Instant,
    acknowledged: bool,
}

async fn acknowledge<T, E>(
    ctx: Context<'_>,
    response: impl Future<Output = Result<T, E>>,
) -> Result<T, E> {
    let sent = std::time::Instant::now();
    let result = response.await;
    if let Some(mut clock) = ctx.invocation_data::<CommandClock>().await
        && !clock.acknowledged
    {
        clock.acknowledged = result.is_ok();
        info!(
            command = ctx.command().name,
            interaction = ctx.id(),
            local_us = sent.duration_since(clock.started).as_micros() as u64,
            ack_ms = clock.started.elapsed().as_millis() as u64,
            success = result.is_ok(),
            "Command acknowledgement"
        );
    }
    result
}

async fn defer(ctx: Context<'_>) -> Result<(), Error> {
    acknowledge(ctx, ctx.defer_ephemeral()).await?;
    Ok(())
}

async fn reply(ctx: Context<'_>, text: impl Into<String>) -> Result<(), Error> {
    let embed = serenity::CreateEmbed::new().description(text);
    acknowledge(
        ctx,
        ctx.send(poise::CreateReply::default().embed(embed).ephemeral(true)),
    )
    .await?;
    Ok(())
}

async fn dismiss(ctx: Context<'_>) {
    if let poise::Context::Application(app) = ctx {
        let _ = app.interaction.delete_response(ctx.http()).await;
    }
}

async fn public(ctx: Context<'_>, text: impl Into<String>) -> Result<(), Error> {
    defer(ctx).await?;
    ctx.data()
        .webhooks
        .send(
            ctx.serenity_context(),
            ctx.channel_id(),
            serenity::CreateEmbed::new().description(text),
            vec![],
        )
        .await?;
    dismiss(ctx).await;
    Ok(())
}

fn user_error(error: &Error) -> String {
    if let Some(e) = error.downcast_ref::<webhooks::PublicMessageError>() {
        return e.to_string();
    }
    if let Some(e) = error.downcast_ref::<media::MediaError>() {
        return e.to_string();
    }
    if let Some(e) = error.downcast_ref::<music::RequestError>() {
        return e.0.clone();
    }
    if error.is::<tokio::time::error::Elapsed>() {
        return "Playback took too long to start.".into();
    }
    "Couldn't complete that request. Check the bot's permissions and server logs.".into()
}

async fn on_error(error: poise::FrameworkError<'_, Data, Error>) {
    use poise::FrameworkError::*;
    match error {
        Setup { error, ctx, .. } => {
            tracing::error!(%error, "Command registration failed");
            ctx.shard.shutdown_clean();
        }
        Command { error, ctx, .. } => {
            warn!(command = ctx.command().name, %error, "Command failed");
            let _ = reply(ctx, user_error(&error)).await;
        }
        EventHandler { error, .. } => warn!(%error, "Discord event failed"),
        other => {
            if let Some(ctx) = other.ctx() {
                let _ = reply(ctx,"You can't use that command here. Check your permissions and command arguments.").await;
            }
        }
    }
}

fn command_guide(
    ids: &HashMap<String, serenity::CommandId>,
) -> serenity::CreateInteractionResponse {
    let message = serenity::CreateInteractionResponseMessage::new()
        .ephemeral(true)
        .embed(music::help(ids));
    serenity::CreateInteractionResponse::Message(message)
}

async fn event(ctx: &serenity::Context, event: &FullEvent, data: &Data) -> Result<(), Error> {
    match event {
        FullEvent::Message { new_message: msg }
            if msg.guild_id.is_some_and(|g| data.accepts(g)) =>
        {
            moderation::message(ctx, data, msg).await?;
        }
        FullEvent::VoiceStateUpdate { old, new }
            if new.guild_id.is_some_and(|g| data.accepts(g)) =>
        {
            let (playback, status) = tokio::join!(
                data.player.voice_update(ctx, data, old.as_ref(), new),
                status::update(ctx, data, old.as_ref(), new)
            );
            playback?;
            status?;
        }
        FullEvent::GuildCreate { guild, .. } if data.accepts(guild.id) => {
            status::refresh(ctx, data, guild.id).await?
        }
        FullEvent::GuildDelete { incomplete, .. }
            if !incomplete.unavailable && data.accepts(incomplete.id) =>
        {
            data.player
                .disconnect(ctx, data, incomplete.id, "Server removed")
                .await;
            data.webhooks.forget(incomplete.id, None).await;
            data.panels.forget(incomplete.id, None).await?;
        }
        FullEvent::ChannelDelete { channel, .. } if data.accepts(channel.guild_id) => {
            data.webhooks
                .forget(channel.guild_id, Some(channel.id))
                .await;
            data.panels
                .forget(channel.guild_id, Some(channel.id))
                .await?;
        }
        FullEvent::InteractionCreate {
            interaction: Interaction::Component(button),
        } if button.guild_id.is_some_and(|g| data.accepts(g)) => {
            let id = button.data.custom_id.as_str();
            if id == panels::SHOW_COMMANDS {
                button
                    .create_response(ctx, command_guide(&data.commands))
                    .await?;
            } else if let Some(feature) = id.strip_prefix("feature:") {
                features::button(ctx, data, button, feature).await?;
            }
        }
        _ => {}
    }
    Ok(())
}

async fn register(
    ctx: &serenity::Context,
    commands: &[BotCommand],
    dev: Option<GuildId>,
    moderation: &moderation::Moderation,
) -> Result<HashMap<String, serenity::CommandId>, Error> {
    let slow = |cmd: &BotCommand| matches!(cmd.name.as_str(), "slowmode" | "unslowmode");
    let enabled = moderation.guilds();
    let registered = if let Some(guild) = dev {
        let list = commands
            .iter()
            .filter(|c| !slow(c) || enabled.contains(&guild))
            .filter_map(BotCommand::create_as_slash_command)
            .collect();
        guild.set_commands(ctx, list).await?
    } else {
        for guild in enabled.iter().chain(moderation.disabled_guilds().iter()) {
            let list = commands
                .iter()
                .filter(|c| slow(c) && enabled.contains(guild))
                .filter_map(BotCommand::create_as_slash_command)
                .collect();
            if let Err(e) = guild.set_commands(ctx, list).await {
                warn!(%guild,%e,"Couldn't register slowmode");
            }
        }
        let list = commands
            .iter()
            .filter(|c| !slow(c))
            .filter_map(BotCommand::create_as_slash_command)
            .collect();
        Command::set_global_commands(ctx, list).await?
    };
    info!(count = registered.len(), "Synced Discord commands");
    Ok(registered.into_iter().map(|c| (c.name, c.id)).collect())
}

async fn database(path: &str) -> Result<sqlx::SqlitePool, Error> {
    let options = SqliteConnectOptions::new()
        .filename(path)
        .create_if_missing(true)
        .journal_mode(SqliteJournalMode::Wal)
        .busy_timeout(Duration::from_secs(5));
    Ok(SqlitePoolOptions::new()
        .max_connections(4)
        .connect_with(options)
        .await?)
}

#[tokio::main]
async fn main() -> Result<(), Error> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "market_pliers=info".into()),
        )
        .init();
    if let Err(e) = dotenvy::dotenv()
        && !e.not_found()
    {
        return Err(e.into());
    }
    let token = setting("RUST_DISCORD_TOKEN")
        .ok_or("Set RUST_DISCORD_TOKEN to a separate Discord bot token")?;
    let dev = setting("DEV_GUILD_ID")
        .map(|s| s.parse::<GuildId>())
        .transpose()?;
    let db = database(&setting("RUST_DATABASE").unwrap_or_else(|| "market-pliers.sqlite3".into()))
        .await?;
    features::init(&db).await?;
    queue_store::init(&db).await?;
    status::init(&db).await?;
    let status = status::Status::new()?;
    let moderation = moderation::Moderation::new(&db).await?;
    let panels = panels::Panels::new(&db).await?;
    let mut commands = features::commands();
    commands.extend(status::commands());
    commands.extend(moderation.commands());
    commands.extend(music::commands());
    let voice = songbird::Songbird::serenity();
    let player = player::Player::new(voice.clone())?;
    let media = media::Media::new().await?;
    let options = poise::FrameworkOptions {
        commands,
        on_error: |error| Box::pin(on_error(error)),
        pre_command: |ctx| {
            Box::pin(async move {
                if let Some(guild) = ctx.guild_id() {
                    ctx.set_invocation_data(CommandClock {
                        started: std::time::Instant::now(),
                        acknowledged: false,
                    })
                    .await;
                    info!(%guild, interaction = ctx.id(), command = ctx.command().name, "Command started");
                }
            })
        },
        post_command: |ctx| {
            Box::pin(async move {
                if let Some(clock) = ctx.invocation_data::<CommandClock>().await {
                    info!(
                        command = ctx.command().name,
                        interaction = ctx.id(),
                        handler_ms = clock.started.elapsed().as_millis() as u64,
                        "Command completed"
                    );
                }
            })
        },
        command_check: Some(|ctx| {
            Box::pin(async move { Ok(ctx.guild_id().is_some_and(|g| ctx.data().accepts(g))) })
        }),
        event_handler: |ctx, e, _, data| Box::pin(event(ctx, e, data)),
        ..Default::default()
    };
    let framework = poise::Framework::builder()
        .options(options)
        .setup(move |ctx, ready, framework| {
            Box::pin(async move {
                let commands =
                    register(ctx, &framework.options().commands, dev, &moderation).await?;
                let data = Data(Arc::new(Inner {
                    db,
                    dev,
                    commands,
                    status,
                    moderation,
                    webhooks: Default::default(),
                    panels,
                    media,
                    lyrics: Default::default(),
                    player,
                }));
                queue_store::restore(&data, &ready.guilds).await?;
                info!(user=%ready.user.name, "Connected to Discord");
                let weak = Arc::downgrade(&data.0);
                tokio::spawn(async move {
                    loop {
                        tokio::time::sleep(Duration::from_secs(300)).await;
                        let Some(inner) = weak.upgrade() else {
                            break;
                        };
                        inner.webhooks.prune().await;
                        inner.player.maintain().await;
                    }
                });
                Ok(data)
            })
        })
        .build();
    let intents = GatewayIntents::GUILDS
        | GatewayIntents::GUILD_MEMBERS
        | GatewayIntents::GUILD_MESSAGES
        | GatewayIntents::MESSAGE_CONTENT
        | GatewayIntents::GUILD_VOICE_STATES;
    let mut client = serenity::ClientBuilder::new(token, intents)
        .framework(framework)
        .register_songbird_with(voice)
        .await?;
    let shards = client.shard_manager.clone();
    tokio::spawn(async move {
        if tokio::signal::ctrl_c().await.is_ok() {
            shards.shutdown_all().await;
        }
    });
    client.start().await?;
    Ok(())
}

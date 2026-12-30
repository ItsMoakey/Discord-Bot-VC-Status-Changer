use crate::{Data, Error, serenity};
use serenity::{
    ApplicationId, ChannelId, ChannelType, Context, CreateActionRow, CreateAllowedMentions,
    CreateEmbed, CreateWebhook, EditWebhookMessage, ExecuteWebhook, GuildId, MessageId,
    Permissions, UserId, Webhook, WebhookType,
};
use std::{
    collections::{HashMap, HashSet},
    fmt,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::{Mutex, OnceCell};

const NAME: &str = "VC Bot";
const MAX_CHANNELS: usize = 512;
const CACHE_TTL: Duration = Duration::from_secs(1800);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Post {
    pub channel: ChannelId,
    pub id: MessageId,
}

// Keep URLs, tokens and raw HTTP errors out of user-facing errors and logs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PublicMessageError(&'static str);

impl fmt::Display for PublicMessageError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.0)
    }
}

impl std::error::Error for PublicMessageError {}

const CHANNEL: PublicMessageError =
    PublicMessageError("Public webhook messages require a server text channel or thread.");
const ACCESS: PublicMessageError = PublicMessageError(
    "Grant the bot Manage Webhooks and access to this channel (and its parent for threads), then try again.",
);
const MISSING: PublicMessageError = PublicMessageError(
    "The public webhook or channel was deleted. Try the command again to recreate the webhook.",
);
const PUBLISH: PublicMessageError = PublicMessageError(
    "Discord could not publish the webhook message. Check channel access and try again.",
);
const UPDATE: PublicMessageError = PublicMessageError(
    "Discord could not update the webhook message. Check channel access and Manage Webhooks permission.",
);
const REMOVE: PublicMessageError =
    PublicMessageError("The new controls were posted, but Discord could not remove the old panel.");

fn status(error: &serenity::Error) -> Option<u16> {
    match error {
        serenity::Error::Http(http) => http.status_code().map(|code| code.as_u16()),
        _ => None,
    }
}

impl From<serenity::Error> for PublicMessageError {
    fn from(error: serenity::Error) -> Self {
        match status(&error) {
            Some(404) => MISSING,
            Some(403) => ACCESS,
            _ => PUBLISH,
        }
    }
}

fn managed(hook: &Webhook, bot: UserId, app: ApplicationId) -> bool {
    hook.kind == WebhookType::Incoming
        && hook.application_id == Some(app)
        && hook.user.as_ref().is_some_and(|user| user.id == bot)
        && hook.name.as_deref() == Some(NAME)
        && hook.token.is_some()
}

struct Endpoint {
    guild: GuildId,
    parent: ChannelId,
    hook: OnceCell<Webhook>,
}

impl Endpoint {
    fn thread(&self, channel: ChannelId) -> Option<ChannelId> {
        (channel != self.parent).then_some(channel)
    }

    async fn webhook(&self, ctx: &Context) -> Result<&Webhook, PublicMessageError> {
        let bot = ctx.cache.current_user().id;
        // A cached token still works after a permission change. Check on every use.
        {
            let guild = ctx.cache.guild(self.guild).ok_or(ACCESS)?;
            let parent = guild.channels.get(&self.parent).ok_or(ACCESS)?;
            let member = guild.members.get(&bot).ok_or(ACCESS)?;
            let required = Permissions::MANAGE_WEBHOOKS | Permissions::VIEW_CHANNEL;
            if !guild.user_permissions_in(parent, member).contains(required) {
                return Err(ACCESS);
            }
        }
        self.hook.get_or_try_init(|| async {
            let app = ctx.http.application_id().unwrap_or_else(|| ApplicationId::new(bot.get()));
            let hooks = self.parent.webhooks(ctx).await?;
            if let Some(hook) = hooks.into_iter().find(|hook| managed(hook, bot, app)) {
                return Ok(hook);
            }
            let request = CreateWebhook::new(NAME).audit_log_reason("Reusable public feature messages");
            let hook = self.parent.create_webhook(ctx, request).await?;
            if !managed(&hook, bot, app) {
                return Err(PublicMessageError("Discord did not return an application-owned webhook for this bot. Check the channel's webhook integrations."));
            }
            Ok(hook)
        }).await
    }
}

#[derive(Default)]
pub struct Webhooks {
    // Thread and parent entries share one initialization lock and one token.
    channels: Mutex<HashMap<ChannelId, (Instant, Arc<Endpoint>)>>,
}

impl Webhooks {
    async fn endpoint(
        &self,
        ctx: &Context,
        id: ChannelId,
    ) -> Result<Arc<Endpoint>, PublicMessageError> {
        if let Some((used, endpoint)) = self.channels.lock().await.get_mut(&id) {
            *used = Instant::now();
            return Ok(Arc::clone(endpoint));
        }
        let channel = id.to_channel(ctx).await?.guild().ok_or(CHANNEL)?;
        let parent = match channel.kind {
            ChannelType::NewsThread | ChannelType::PrivateThread | ChannelType::PublicThread => {
                channel.parent_id.ok_or(CHANNEL)?
            }
            _ if channel.is_text_based() => id,
            _ => return Err(CHANNEL),
        };
        let mut entries = self.channels.lock().await;
        let endpoint = entries
            .values()
            .find(|(_, e)| e.parent == parent)
            .map(|(_, e)| Arc::clone(e))
            .unwrap_or_else(|| {
                Arc::new(Endpoint {
                    guild: channel.guild_id,
                    parent,
                    hook: OnceCell::new(),
                })
            });
        entries.insert(id, (Instant::now(), Arc::clone(&endpoint)));
        if entries.len() > MAX_CHANNELS
            && let Some((&oldest, _)) = entries.iter().min_by_key(|(_, (used, _))| *used)
        {
            entries.remove(&oldest);
        }
        Ok(endpoint)
    }

    pub async fn prune(&self) -> usize {
        let mut entries = self.channels.lock().await;
        entries.retain(|_, (used, _)| used.elapsed() < CACHE_TTL);
        entries
            .values()
            .filter_map(|(_, e)| e.hook.get().map(|hook| hook.id))
            .collect::<HashSet<_>>()
            .len()
    }

    pub async fn forget(&self, guild: GuildId, channel: Option<ChannelId>) {
        self.channels.lock().await.retain(|id, (_, e)| {
            e.guild != guild || channel.is_some_and(|ch| *id != ch && e.parent != ch)
        });
    }

    pub(super) async fn in_guild(&self, ctx: &Context, channel: ChannelId, guild: GuildId) -> bool {
        self.endpoint(ctx, channel)
            .await
            .is_ok_and(|e| e.guild == guild)
    }

    async fn failed(
        &self,
        endpoint: &Arc<Endpoint>,
        error: serenity::Error,
        fallback: PublicMessageError,
    ) -> PublicMessageError {
        let status = status(&error);
        if matches!(status, Some(401 | 404)) {
            self.channels
                .lock()
                .await
                .retain(|_, (_, e)| !Arc::ptr_eq(e, endpoint));
        }
        match status {
            Some(404) if fallback == UPDATE => PublicMessageError(
                "The public webhook or message was deleted. Run the command again.",
            ),
            Some(404) => MISSING,
            Some(403) => ACCESS,
            _ => fallback,
        }
    }

    async fn publish(
        &self,
        ctx: &Context,
        channel: ChannelId,
        mut request: ExecuteWebhook,
    ) -> Result<Post, Error> {
        let endpoint = self.endpoint(ctx, channel).await?;
        let hook = endpoint.webhook(ctx).await?;
        let bot = ctx.cache.current_user().id;
        {
            let guild = ctx.cache.guild(endpoint.guild).ok_or(ACCESS)?;
            let author = guild.members.get(&bot).ok_or(ACCESS)?;
            request = request
                .username(author.display_name())
                .avatar_url(author.face())
                .allowed_mentions(CreateAllowedMentions::new().replied_user(false));
        }
        if let Some(id) = endpoint.thread(channel) {
            request = request.in_thread(id);
        }
        match hook.execute(ctx, true, request).await {
            Ok(Some(message)) => Ok(Post {
                channel: message.channel_id,
                id: message.id,
            }),
            Ok(None) => Err(PUBLISH.into()),
            Err(error) => Err(self.failed(&endpoint, error, PUBLISH).await.into()),
        }
    }

    pub async fn send(
        &self,
        ctx: &Context,
        channel: ChannelId,
        embed: CreateEmbed,
        rows: Vec<CreateActionRow>,
    ) -> Result<Post, Error> {
        self.publish(
            ctx,
            channel,
            ExecuteWebhook::new().embed(embed).components(rows),
        )
        .await
    }

    pub async fn edit(
        &self,
        ctx: &Context,
        post: &Post,
        embed: CreateEmbed,
        rows: Vec<CreateActionRow>,
    ) -> Result<(), Error> {
        let endpoint = self.endpoint(ctx, post.channel).await?;
        let hook = endpoint.webhook(ctx).await?;
        let mut request = EditWebhookMessage::new()
            .content("")
            .embed(embed)
            .components(rows)
            .allowed_mentions(CreateAllowedMentions::new().replied_user(false));
        if let Some(thread) = endpoint.thread(post.channel) {
            request = request.in_thread(thread);
        }
        match hook.edit_message(ctx, post.id, request).await {
            Ok(_) => Ok(()),
            Err(error) => Err(self.failed(&endpoint, error, UPDATE).await.into()),
        }
    }

    pub async fn delete(&self, ctx: &Context, post: &Post) -> Result<(), Error> {
        match self.remove(ctx, post).await {
            Ok(()) | Err(MISSING) => Ok(()),
            Err(error) => Err(error.into()),
        }
    }

    async fn remove(&self, ctx: &Context, post: &Post) -> Result<(), PublicMessageError> {
        let endpoint = self.endpoint(ctx, post.channel).await?;
        let hook = endpoint.webhook(ctx).await?;
        let thread = endpoint.thread(post.channel);
        // An imported reference isn't proof of ownership. Never use the bot's
        // Manage Messages permission to remove arbitrary channel messages.
        match hook.get_message(ctx, thread, post.id).await {
            Ok(message)
                if message.webhook_id == Some(hook.id) && message.channel_id == post.channel => {}
            Ok(_) => {
                return Err(PublicMessageError(
                    "That message does not belong to the bot's managed webhook.",
                ));
            }
            Err(error) => return Err(self.failed(&endpoint, error, REMOVE).await),
        }
        match hook.delete_message(ctx, thread, post.id).await {
            Ok(()) => Ok(()),
            Err(error) => Err(self.failed(&endpoint, error, REMOVE).await),
        }
    }
}

pub async fn raw(
    ctx: &Context,
    data: &Data,
    channel: ChannelId,
    text: String,
) -> Result<(), Error> {
    data.webhooks
        .publish(ctx, channel, ExecuteWebhook::new().content(text))
        .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn matching_name_and_token_do_not_prove_ownership() {
        let mut webhook: Webhook = serde_json::from_value(serde_json::json!({
            "id": "22", "type": 1, "name": NAME, "token": "local-test",
            "user": {"id":"42", "username":"bot", "discriminator":"0", "avatar":null},
            "application_id": "41"
        }))
        .unwrap();
        let bot = UserId::new(42);
        let app = ApplicationId::new(42);
        assert!(!managed(&webhook, bot, app));
        webhook.application_id = Some(app);
        assert!(managed(&webhook, bot, app));
        webhook.user = None;
        assert!(!managed(&webhook, bot, app));
    }

    #[tokio::test]
    async fn deleting_a_thread_keeps_its_parent_but_not_vice_versa() {
        let hooks = Webhooks::default();
        let guild = GuildId::new(1);
        let parent = ChannelId::new(5);
        let thread = ChannelId::new(6);
        let sibling = ChannelId::new(7);
        let endpoint = Arc::new(Endpoint {
            guild,
            parent,
            hook: OnceCell::new(),
        });
        for id in [parent, thread, sibling] {
            hooks
                .channels
                .lock()
                .await
                .insert(id, (Instant::now(), endpoint.clone()));
        }
        hooks.forget(guild, Some(thread)).await;
        {
            let entries = hooks.channels.lock().await;
            assert!(!entries.contains_key(&thread));
            assert!(entries.contains_key(&parent));
            assert!(entries.contains_key(&sibling));
        }
        hooks.forget(guild, Some(parent)).await;
        assert!(hooks.channels.lock().await.is_empty());
    }
}

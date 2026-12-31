use crate::{
    BotCommand, Context, Data, Error, dismiss,
    media::Info,
    player::{Item, State},
    public, reply,
    serenity::{AutocompleteChoice, ChannelId, CommandId, CreateEmbed},
    user_error,
    webhooks::Post,
};
use rand::seq::SliceRandom;
use std::sync::Arc;
use std::{
    collections::HashMap,
    time::{Duration, Instant},
};
use tokio::sync::oneshot;
use tokio_util::sync::CancellationToken;

#[derive(Debug)]
pub struct RequestError(pub String);
impl std::fmt::Display for RequestError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for RequestError {}
fn rejected(text: impl Into<String>) -> Error {
    Box::new(RequestError(text.into()))
}

pub fn commands() -> Vec<BotCommand> {
    vec![
        play(),
        karaoke(),
        controls(),
        queue(),
        nowplaying(),
        pause(),
        resume(),
        skip(),
        leave(),
        repeat(),
        shuffle(),
        reorder(),
        lyrics(),
    ]
}

pub fn help(ids: &HashMap<String, CommandId>) -> CreateEmbed {
    let cmd = |name: &str| {
        ids.get(name)
            .map_or_else(|| format!("`/{name}`"), |id| format!("</{name}:{id}>"))
    };
    CreateEmbed::new().title("Music commands").description("Choose a command to open it in Discord. Join the bot's voice channel to change playback.")
        .field("Play",format!("{} Search or paste a link\n{} Prepare an instrumental\n{} Bring the player here",cmd("play"),cmd("karaoke"),cmd("controls")),false)
        .field("Playback",format!("{} · {} · {} · {} · {}",cmd("pause"),cmd("resume"),cmd("skip"),cmd("loop"),cmd("leave")),false)
        .field("Queue",format!("{} · {} · {}\n{} Move a song by position",cmd("nowplaying"),cmd("queue"),cmd("shuffle"),cmd("move")),false)
        .field("Lyrics",format!("{} Toggle lyrics, or choose live, full, previous or next.",cmd("lyrics")),false)
        .field("Settings",format!("{} Toggle the arrival sound (Manage Channels).",cmd("joinsound")),false)
}
fn key(karaoke: bool) -> &'static str {
    if karaoke { "karaoke" } else { "music" }
}
fn voice(ctx: Context<'_>) -> Option<ChannelId> {
    ctx.guild()?.voice_states.get(&ctx.author().id)?.channel_id
}
async fn suggestions(ctx: Context<'_>, query: &str) -> Vec<AutocompleteChoice> {
    let Some(guild) = ctx.guild_id() else {
        return vec![];
    };
    let data = ctx.data();
    let query = query.trim();
    if !data.accepts(guild)
        || query.chars().count() < 2
        || !data
            .enabled(guild, key(ctx.command().name == "karaoke"))
            .await
            .unwrap_or(false)
    {
        return vec![];
    }
    let started = Instant::now();
    let (choices, outcome) = match tokio::time::timeout(
        Duration::from_millis(2300),
        data.media.search(ctx.author().id.get(), query),
    )
    .await
    {
        Ok(Ok(choices)) => (choices, "ok"),
        Ok(Err(_)) => (Vec::new(), "worker_error"),
        Err(_) => (Vec::new(), "timeout"),
    };
    tracing::info!(%guild, outcome, results=choices.len(), autocomplete_us=started.elapsed().as_micros() as u64, "Autocomplete completed");
    choices
}

/// Play or queue music from a search, song link or playlist.
#[poise::command(slash_command, guild_only)]
async fn play(
    ctx: Context<'_>,
    #[description = "Type a song name or paste a song or playlist link"]
    #[autocomplete = "suggestions"]
    query: String,
) -> Result<(), Error> {
    request(ctx, query.trim(), false).await
}

/// Remove vocals and queue a single song with lyrics.
#[poise::command(slash_command, guild_only)]
async fn karaoke(
    ctx: Context<'_>,
    #[description = "Type a song name or paste a single song link"]
    #[autocomplete = "suggestions"]
    query: String,
) -> Result<(), Error> {
    request(ctx, query.trim(), true).await
}

async fn prepare(
    data: &Data,
    query: &str,
    karaoke: bool,
    requester: &str,
) -> Result<Vec<Item>, Error> {
    if karaoke {
        let (info, audio) = data.media.instrumental(query).await?;
        return Ok(vec![Item {
            info,
            requester: requester.into(),
            instrumental: Some(audio),
            restored_karaoke: false,
        }]);
    }
    Ok(data
        .media
        .tracks(query)
        .await?
        .into_iter()
        .map(|info| Item {
            info,
            requester: requester.into(),
            instrumental: None,
            restored_karaoke: false,
        })
        .collect())
}

// A slow webhook must not hold the room lock or delay voice and audio setup.
async fn announce(ctx: Context<'_>, text: String) -> Result<Post, Error> {
    tokio::time::timeout(
        Duration::from_secs(3),
        ctx.data().webhooks.send(
            ctx.serenity_context(),
            ctx.channel_id(),
            CreateEmbed::new().description(text),
            vec![],
        ),
    )
    .await
    .map_err(|_| rejected("Discord took too long to post the playback update."))?
}

struct Queued {
    message: String,
    loading: Option<oneshot::Sender<Post>>,
}

impl Queued {
    fn accept(
        s: &mut State,
        tracks: Vec<Item>,
        channel: ChannelId,
    ) -> (Self, Option<oneshot::Receiver<Post>>) {
        let first = s.current.is_none() && s.queue.is_empty();
        let title = if tracks.len() == 1 {
            format!(
                "**{}**",
                tracks[0].info.title.chars().take(500).collect::<String>()
            )
        } else if tracks.len() == 50 {
            "the first 50 playlist tracks".into()
        } else {
            format!("{} playlist tracks", tracks.len())
        };
        let label = if first { "Loading" } else { "Queued" };
        let (loading, receiver) = if first {
            let (tx, rx) = oneshot::channel();
            (Some(tx), Some(rx))
        } else {
            (None, None)
        };
        s.text = Some(channel);
        s.queue.extend(tracks);
        (
            Self {
                message: format!("{label}: {title}"),
                loading,
            },
            receiver,
        )
    }

    async fn publish(self, ctx: Context<'_>) -> Result<(), Error> {
        match announce(ctx, self.message).await {
            Ok(post) => {
                if let Some(notify) = self.loading
                    && let Err(obsolete) = notify.send(post)
                {
                    let _ = ctx
                        .data()
                        .webhooks
                        .delete(ctx.serenity_context(), &obsolete)
                        .await;
                }
                dismiss(ctx).await;
                Ok(())
            }
            Err(error) => {
                drop(self.loading);
                let reason = user_error(&error);
                tracing::warn!(guild=?ctx.guild_id(), %reason, "Request queued without a playback announcement");
                reply(ctx, format!("Request queued. I couldn't post the update. {reason} Use `/queue` to check playback.")).await
            }
        }
    }
}

async fn request(ctx: Context<'_>, query: &str, karaoke: bool) -> Result<(), Error> {
    let guild = ctx.guild_id().unwrap();
    let data = ctx.data();
    let player = &data.player;
    if !data.enabled(guild, key(karaoke)).await? {
        return reply(
            ctx,
            "This feature is disabled. A member with Manage Server can enable it with `/toggle`.",
        )
        .await;
    }
    if query.is_empty() {
        return reply(ctx, "Enter a song name or a public link.").await;
    }
    crate::defer(ctx).await?;
    let Some(channel) = voice(ctx) else {
        return reply(ctx, "Join a voice channel first.").await;
    };
    let room = player.room(guild).await;
    let user = ctx.author().id;
    let requester = ctx.author_member().await.map_or_else(
        || ctx.author().name.clone(),
        |m| m.display_name().to_string(),
    );
    let _order = if karaoke {
        None
    } else {
        Some(room.requests.lock().await)
    };
    let token = Arc::new(CancellationToken::new());
    {
        let mut s = room.state.lock().await;
        let denied = if s.saved() {
            Some("There's a saved queue. Use `/resume` to play it or `/leave` to clear it first.")
        } else if s.voice.is_some_and(|c| c != channel) {
            Some("Join my voice channel first.")
        } else if s.queue.len() >= player.max_queue {
            Some("The queue is full.")
        } else if karaoke && s.preparing.is_some() {
            Some("Already preparing karaoke. Please wait.")
        } else if s
            .cooldowns
            .get(&user)
            .is_some_and(|at| at.elapsed() < player.cooldown)
        {
            Some("Please wait before requesting another song.")
        } else {
            None
        };
        if let Some(reason) = denied {
            drop(s);
            return reply(ctx, reason).await;
        }
        if !player.cooldown.is_zero() {
            s.cooldowns.insert(user, Instant::now());
        }
        s.voice = Some(channel);
        if karaoke {
            s.preparing = Some(token.clone());
        } else {
            s.loading = Some(token.clone());
        }
    }
    let started = Instant::now();
    let preparation = async {
        let work = prepare(data, query, karaoke, &requester);
        tokio::select! { biased;
            _ = token.cancelled() => Ok(Vec::new()),
            result = async {
                if karaoke { work.await } else { tokio::time::timeout(player.timeout, work).await? }
            } => result,
        }
    };
    let (outcome, progress) = tokio::join!(preparation, async {
        if !karaoke {
            return None;
        }
        match announce(
            ctx,
            "Preparing the instrumental. This may take a few minutes.".into(),
        )
        .await
        {
            Ok(post) => Some(post),
            Err(error) => {
                tracing::warn!(%guild, reason=%user_error(&error), "Couldn't post karaoke progress");
                None
            }
        }
    });
    let prepare_ms = started.elapsed().as_millis() as u64;
    match &outcome {
        Ok(tracks) if !tracks.is_empty() => {
            tracing::info!(%guild, karaoke, prepare_ms, tracks=tracks.len(), "Request prepared")
        }
        Err(error) => {
            tracing::warn!(%guild, karaoke, prepare_ms, reason=%user_error(error), "Request preparation failed")
        }
        _ => {}
    }
    let mut s = room.state.lock().await;
    let slot = if karaoke {
        &mut s.preparing
    } else {
        &mut s.loading
    };
    // A disconnect can replace this reservation while the worker is winding down.
    if slot.as_ref().is_some_and(|t| Arc::ptr_eq(t, &token)) {
        *slot = None;
    }
    let accepted: Result<_, Error> = async {
        if token.is_cancelled() {
            return Err(rejected("Request cancelled."));
        }
        let tracks = outcome?;
        if tracks.is_empty() {
            return Err(rejected("No playable songs found."));
        }
        if !data.enabled(guild, key(karaoke)).await? {
            return Err(rejected("Playback was disabled."));
        }
        if voice(ctx) != Some(channel) || s.voice != Some(channel) {
            return Err(rejected("Join my voice channel before adding music."));
        }
        if s.queue.len() + tracks.len() > player.max_queue {
            return Err(rejected(format!(
                "Not enough room. The queue holds {} waiting songs. Nothing was added.",
                player.max_queue
            )));
        }
        let (queued, loading) = Queued::accept(&mut s, tracks, ctx.channel_id());
        s.persist(data, guild).await;
        room.wake(&mut s, ctx.serenity_context(), data, guild, loading);
        Ok(queued)
    }
    .await;
    let refresh = accepted.is_ok() && s.current.is_some();
    if accepted.is_err() && !s.busy() {
        if data.player.connected(guild) {
            room.wake(&mut s, ctx.serenity_context(), data, guild, None);
        } else {
            s.voice = None;
        }
    }
    drop(s);
    drop(_order);
    let progress_text = if accepted.is_ok() {
        "Karaoke ready."
    } else {
        "Karaoke not queued."
    };
    let (result, ()) = tokio::join!(
        async {
            match accepted {
                Ok(queued) => queued.publish(ctx).await,
                Err(error) => reply(ctx, user_error(&error)).await,
            }
        },
        async {
            if let Some(post) = progress
                && let Err(e) = data
                    .webhooks
                    .edit(
                        ctx.serenity_context(),
                        &post,
                        CreateEmbed::new().description(progress_text),
                        vec![],
                    )
                    .await
            {
                tracing::warn!(%e,"Couldn't finalize karaoke progress");
            }
        }
    );
    result?;
    if refresh {
        room.refresh(ctx.serenity_context(), data, guild, false, None)
            .await;
    }
    Ok(())
}

#[derive(poise::ChoiceParameter, Clone, Copy)]
enum View {
    #[name = "live"]
    Live,
    #[name = "full"]
    Full,
    #[name = "previous"]
    Previous,
    #[name = "next"]
    Next,
}

enum Action {
    Controls,
    Queue,
    Now,
    Skip,
    Pause,
    Resume,
    Leave,
    Repeat,
    Shuffle,
    Move(usize, usize),
    Lyrics(Option<View>),
}

fn description(info: &Info) -> String {
    let time = match info.duration {
        Some(s) if s >= 3600 => format!("{}:{:02}:{:02}", s / 3600, s / 60 % 60, s % 60),
        Some(s) => format!("{}:{:02}", s / 60, s % 60),
        None => "live/unknown".into(),
    };
    format!(
        "{} [{time}]",
        info.title.chars().take(150).collect::<String>()
    )
}
fn listing(s: &State, now: bool) -> String {
    let mut lines = Vec::new();
    if let Some(current) = &s.current {
        lines.push(format!("**Now:** {}", description(&current.info)));
        let url = &current.info.webpage_url;
        if now && (url.starts_with("https://") || url.starts_with("http://")) {
            lines.push(url.clone());
        }
    }
    if s.saved() {
        lines
            .push("Saved queue. Join voice and use `/resume` to play or `/leave` to clear.".into());
    }
    if !now {
        for (i, item) in s.queue.iter().take(10).enumerate() {
            lines.push(format!("{}. {}", i + 1, description(&item.info)));
        }
        if s.queue.len() > 10 {
            lines.push(format!("...and {} more", s.queue.len() - 10));
        }
    }
    if lines.is_empty() {
        if now {
            "Nothing is playing.".into()
        } else {
            "The queue is empty.".into()
        }
    } else {
        lines.join("\n")
    }
}

fn move_track(state: &mut State, position: usize, to: usize) -> Option<String> {
    let song = state.queue.remove(position.checked_sub(1)?)?;
    let index = to.saturating_sub(1).min(state.queue.len());
    let text = format!("Moved **{}** to position {}.", song.info.title, index + 1);
    state.queue.insert(index, song);
    if position == 1 || index == 0 {
        state.invalidate_preload();
    }
    Some(text)
}

async fn control(ctx: Context<'_>, action: Action) -> Result<(), Error> {
    let guild = ctx.guild_id().unwrap();
    let data = ctx.data();
    let discord = ctx.serenity_context();
    if !data.enabled(guild, "music").await? && !data.enabled(guild, "karaoke").await? {
        return reply(ctx, "Music and karaoke are disabled here.").await;
    }
    crate::defer(ctx).await?;
    let room = data.player.room(guild).await;
    let mut s = room.state.lock().await;
    match action {
        Action::Queue | Action::Now => {
            let text = listing(&s, matches!(action, Action::Now));
            drop(s);
            return reply(ctx, text).await;
        }
        Action::Controls => {
            s.text = Some(ctx.channel_id());
            drop(s);
            room.show(discord, data, guild, true, None).await?;
            dismiss(ctx).await;
            return Ok(());
        }
        _ => {}
    }
    if s.saved() {
        let Some(channel) = voice(ctx) else {
            drop(s);
            return reply(ctx, "Join a voice channel first.").await;
        };
        match action {
            Action::Resume => {
                s.voice = Some(channel);
                s.text = Some(ctx.channel_id());
                room.wake(&mut s, discord, data, guild, None);
                drop(s);
                return reply(ctx, "Starting the saved queue from the first song.").await;
            }
            Action::Leave => {
                s.queue.clear();
                s.persist(data, guild).await;
                drop(s);
                return reply(ctx, "Cleared the saved queue.").await;
            }
            _ => {
                drop(s);
                return reply(ctx, "Use `/resume` to start the saved queue first.").await;
            }
        }
    }
    if s.voice.is_none() || s.voice != voice(ctx) {
        drop(s);
        return reply(ctx, "Join my voice channel before changing playback.").await;
    }
    let (message, publish) = match action {
        Action::Leave => {
            drop(s);
            data.player
                .disconnect(discord, data, guild, "Disconnected")
                .await;
            return public(ctx, "Disconnected from voice.").await;
        }
        Action::Skip => (
            if s.skip() {
                s.persist(data, guild).await;
                "Skipped."
            } else {
                "Nothing is playing."
            }
            .to_owned(),
            false,
        ),
        Action::Pause | Action::Resume => {
            let pause = matches!(action, Action::Pause);
            if let Some(active) = s.current.as_mut()
                && let Some(handle) = &active.handle
                && active.paused != pause
            {
                if pause {
                    handle.pause()?;
                } else {
                    handle.play()?;
                }
                active.paused = pause;
                if pause {
                    s.invalidate_preload();
                }
                (if pause { "Paused." } else { "Resumed." }.to_owned(), false)
            } else {
                (
                    if pause {
                        "Nothing is playing."
                    } else {
                        "Nothing is paused."
                    }
                    .to_owned(),
                    false,
                )
            }
        }
        Action::Repeat => {
            s.looping = !s.looping;
            s.invalidate_preload();
            (
                format!("Loop is now **{}**.", if s.looping { "on" } else { "off" }),
                true,
            )
        }
        Action::Shuffle => {
            s.queue.make_contiguous().shuffle(&mut rand::rng());
            s.invalidate_preload();
            s.persist(data, guild).await;
            ("Queue shuffled.".into(), true)
        }
        Action::Move(from, to) => match move_track(&mut s, from, to) {
            Some(t) => {
                s.persist(data, guild).await;
                (t, true)
            }
            None => (format!("There's no song at position {from}."), false),
        },
        Action::Lyrics(view) => {
            use poise::ChoiceParameter;
            let Some(active) = s.current.as_mut().filter(|a| a.handle.is_some()) else {
                drop(s);
                return reply(ctx, "Nothing is playing.").await;
            };
            let message = if let Some(view) = view {
                data.lyrics
                    .control(guild, view.name())
                    .await
                    .unwrap_or_else(|e| e.to_string())
            } else {
                match data.lyrics.toggle(guild).await {
                    Ok(on) => {
                        active.lyrics = on;
                        format!("Lyrics are now **{}**.", if on { "on" } else { "off" })
                    }
                    Err(e) => e.to_string(),
                }
            };
            (message, false)
        }
        _ => unreachable!(),
    };
    drop(s);
    if publish {
        public(ctx, message).await?;
    } else {
        reply(ctx, message).await?;
    }
    room.refresh(discord, data, guild, false, None).await;
    Ok(())
}

macro_rules! playback_command {
    ($name:ident,$external:literal,$help:literal,$action:ident) => {
        #[doc=$help]
        #[poise::command(slash_command,guild_only,rename=$external)]
        async fn $name(ctx: Context<'_>) -> Result<(), Error> {
            control(ctx, Action::$action).await
        }
    };
}
playback_command!(
    controls,
    "controls",
    "Bring the current player and command guide here.",
    Controls
);
playback_command!(
    queue,
    "queue",
    "Show the current song and waiting queue.",
    Queue
);
playback_command!(nowplaying, "nowplaying", "Show the current song.", Now);
playback_command!(pause, "pause", "Pause playback.", Pause);
playback_command!(
    resume,
    "resume",
    "Resume playback or start the saved queue after a restart.",
    Resume
);
playback_command!(
    skip,
    "skip",
    "Skip a playing or loading track, or cancel pending karaoke.",
    Skip
);
playback_command!(
    leave,
    "leave",
    "Clear the queue and disconnect from voice.",
    Leave
);
playback_command!(repeat, "loop", "Toggle repeating the current song.", Repeat);
playback_command!(shuffle, "shuffle", "Shuffle the waiting queue.", Shuffle);

/// Move a song to another position in the waiting queue.
#[poise::command(slash_command, guild_only, rename = "move")]
async fn reorder(
    ctx: Context<'_>,
    #[description = "Current position"]
    #[min = 1]
    position: u32,
    #[description = "New position, defaults to next up"]
    #[min = 1]
    to: Option<u32>,
) -> Result<(), Error> {
    control(
        ctx,
        Action::Move(position as usize, to.unwrap_or(1) as usize),
    )
    .await
}

/// Toggle lyrics or change the shared lyrics view.
#[poise::command(slash_command, guild_only)]
async fn lyrics(
    ctx: Context<'_>,
    #[description = "Live, full, previous or next. Omit to toggle lyrics."] action: Option<View>,
) -> Result<(), Error> {
    control(ctx, Action::Lyrics(action)).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn abandoned_announcement_does_not_lose_or_reorder_requests() {
        let mut state = State::default();
        let item = |title: &str| Item {
            info: Info {
                title: title.to_owned(),
                ..Default::default()
            },
            requester: "listener".to_owned(),
            instrumental: None,
            restored_karaoke: false,
        };
        let channel = ChannelId::new(1);
        let (pending, loading) = Queued::accept(&mut state, vec![item("first")], channel);
        let (_, next_loading) =
            Queued::accept(&mut state, vec![item("second"), item("third")], channel);
        assert!(next_loading.is_none());
        drop(pending);
        assert!(loading.unwrap().await.is_err());
        assert_eq!(
            state
                .queue
                .iter()
                .map(|item| item.info.title.as_str())
                .collect::<Vec<_>>(),
            ["first", "second", "third"]
        );
        assert!(state.skip());
        assert_eq!(state.queue.front().unwrap().info.title, "second");
    }

    #[test]
    fn moving_beyond_the_queue_keeps_every_recording_and_its_requester() {
        let mut state = State::default();
        for url in ["one", "two", "three"] {
            state.queue.push_back(Item {
                info: Info {
                    title: "same title".into(),
                    webpage_url: url.into(),
                    ..Info::default()
                },
                requester: format!("from {url}"),
                instrumental: None,
                restored_karaoke: false,
            });
        }
        assert!(move_track(&mut state, 4, 1).is_none());
        move_track(&mut state, 1, 12).unwrap();
        assert_eq!(
            state
                .queue
                .iter()
                .map(|item| item.info.webpage_url.as_str())
                .collect::<Vec<_>>(),
            ["two", "three", "one"]
        );
        assert_eq!(state.queue[2].requester, "from one");
        move_track(&mut state, 3, 1).unwrap();
        assert_eq!(state.queue[0].info.webpage_url, "one");
    }

    #[test]
    fn guide_links_to_registered_slash_commands_including_renamed_actions() -> Result<(), Error> {
        let commands = commands().into_iter().chain(crate::features::commands());
        let ids = commands
            .enumerate()
            .map(|(i, c)| (c.name, CommandId::new(i as u64 + 1)))
            .collect::<HashMap<_, _>>();
        let guide = serde_json::to_string(&help(&ids))?;
        for name in [
            "play",
            "karaoke",
            "queue",
            "nowplaying",
            "skip",
            "loop",
            "move",
            "pause",
            "resume",
            "shuffle",
            "controls",
            "leave",
            "lyrics",
            "joinsound",
        ] {
            assert!(
                guide.contains(&format!("</{name}:{}>", ids[name])),
                "missing {name}"
            );
        }
        Ok(())
    }
}

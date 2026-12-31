use crate::{
    Data, Error,
    media::{Info, Instrumental},
    panels::Snapshot,
    serenity::{self, ChannelId, GuildId, UserId},
    setting,
    webhooks::Post,
};
use songbird::{
    Event, EventContext, EventHandler, Songbird, TrackEvent,
    events::EventData,
    input::{File, Input, codecs},
    tracks::{PlayMode, Track, TrackHandle},
};
use std::{
    collections::{HashMap, VecDeque},
    path::PathBuf,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::{Mutex, oneshot};
use tokio_util::sync::CancellationToken;
use tracing::{info, warn};

pub struct Player {
    voice: Arc<Songbird>,
    rooms: Mutex<HashMap<GuildId, Arc<Room>>>,
    pub join_file: PathBuf,
    pub max_queue: usize,
    pub cooldown: Duration,
    pub timeout: Duration,
}

#[derive(Default)]
pub struct Room {
    pub state: Mutex<State>,
    pub requests: Mutex<()>,
    display: Mutex<()>,
}

pub struct Item {
    pub info: Info,
    pub requester: String,
    pub instrumental: Option<Instrumental>,
}
impl Item {
    pub fn karaoke(&self) -> bool {
        self.instrumental.is_some()
    }
}

pub struct Active {
    pub info: Info,
    requester: String,
    karaoke: bool,
    pub lyrics: bool,
    pub handle: Option<TrackHandle>,
    pub paused: bool,
    pub stop: CancellationToken,
}

#[derive(Default)]
pub struct State {
    pub queue: VecDeque<Item>,
    pub current: Option<Active>,
    pub voice: Option<ChannelId>,
    pub text: Option<ChannelId>,
    pub looping: bool,
    pub preparing: Option<Arc<CancellationToken>>,
    pub loading: Option<Arc<CancellationToken>>,
    pub idle: Option<CancellationToken>,
    pub cooldowns: HashMap<UserId, Instant>,
    pub notice: String,
    driver: Option<CancellationToken>,
}
impl State {
    pub fn pending(&self) -> bool {
        self.preparing.is_some() || self.loading.is_some()
    }
    pub fn busy(&self) -> bool {
        self.current.is_some() || !self.queue.is_empty() || self.pending()
    }
    pub fn skip(&mut self) -> bool {
        self.looping = false;
        if let Some(active) = &self.current {
            active.stop.cancel();
        } else if !self.queue.is_empty() {
            self.queue.pop_front();
        } else if let Some(load) = self.loading.as_ref().or(self.preparing.as_ref()) {
            load.cancel();
        } else {
            return false;
        }
        true
    }
    fn disable(&mut self, karaoke: bool) {
        self.queue.retain(|item| item.karaoke() != karaoke);
        if let Some(token) = if karaoke {
            &self.preparing
        } else {
            &self.loading
        } {
            token.cancel();
        }
        if let Some(active) = &self.current
            && active.karaoke == karaoke
        {
            self.looping = false;
            active.stop.cancel();
        }
    }
    fn snapshot(&self) -> Snapshot {
        let active = self.current.as_ref().filter(|a| a.handle.is_some());
        Snapshot {
            voice: self.voice,
            title: active.map(|a| a.info.title.clone()),
            duration: active.and_then(|a| a.info.duration),
            requester: active.map(|a| a.requester.clone()).unwrap_or_default(),
            paused: active.is_some_and(|a| a.paused),
            looping: self.looping,
            lyrics: active.is_some_and(|a| a.lyrics),
            queued: self.queue.len(),
            notice: self.notice.clone(),
        }
    }
}

impl Player {
    pub fn new(voice: Arc<Songbird>) -> Result<Self, Error> {
        let number = |name: &str, default: u64| {
            setting(name)
                .map(|s| s.parse::<u64>())
                .unwrap_or(Ok(default))
        };
        Ok(Self {
            voice,
            rooms: Mutex::default(),
            join_file: setting("JOIN_SOUND_FILE")
                .unwrap_or_else(|| "join.mp3".into())
                .into(),
            max_queue: number("MAX_QUEUE_SIZE", 100)?.max(1) as usize,
            cooldown: Duration::from_secs(number("REQUEST_COOLDOWN", 3)?),
            timeout: Duration::from_secs(number("PLAYBACK_START_TIMEOUT", 20)?.max(1)),
        })
    }
    pub async fn room(&self, guild: GuildId) -> Arc<Room> {
        self.rooms.lock().await.entry(guild).or_default().clone()
    }
    pub fn connected(&self, guild: GuildId) -> bool {
        self.voice.get(guild).is_some()
    }
    pub async fn maintain(&self) {
        let mut rooms = self.rooms.lock().await;
        let mut queued = 0;
        let mut pending = 0;
        rooms.retain(|_, room| {
            let Ok(mut s) = room.state.try_lock() else {
                return true;
            };
            s.cooldowns.retain(|_, at| at.elapsed() < self.cooldown);
            queued += s.queue.len();
            pending += usize::from(s.pending());
            Arc::strong_count(room) > 1 || s.voice.is_some() || s.busy() || !s.cooldowns.is_empty()
        });
        info!(
            voice = self.voice.iter().count(),
            queued, pending, "Playback resources"
        );
    }
    pub async fn disable(&self, ctx: &serenity::Context, data: &Data, guild: GuildId, key: &str) {
        let room = self.room(guild).await;
        room.state.lock().await.disable(key == "karaoke");
        room.refresh(ctx, data, guild, false, None).await;
    }
    pub async fn disconnect(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        reason: &str,
    ) {
        let room = self.room(guild).await;
        let state = room.state.lock().await;
        self.close(ctx, data, guild, reason, &room, state).await;
    }

    async fn close(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        reason: &str,
        room: &Room,
        mut state: tokio::sync::MutexGuard<'_, State>,
    ) {
        if let Some(token) = state.driver.take() {
            token.cancel();
        }
        let idle = state.idle.take();
        if let Some(token) = &idle {
            token.cancel();
        }
        if let Some(active) = state.current.take() {
            active.stop.cancel();
            if let Some(handle) = active.handle {
                let _ = handle.stop();
            }
        }
        if let Some(token) = state.loading.take() {
            token.cancel();
        }
        if let Some(token) = state.preparing.take() {
            token.cancel();
        }
        state.voice = None;
        state.queue.clear();
        state.looping = false;
        // The disconnected panel already shows the status. Keep the last
        // playback failure visible after the idle grace period expires.
        if idle.is_none() || reason != "Disconnected" || state.notice.is_empty() {
            state.notice = reason.into();
        }
        if self.voice.get(guild).is_some() {
            let _ = self.voice.remove(guild).await;
        }
        data.lyrics.finish(guild, reason).await;
        drop(state);
        if reason != "Server removed" {
            room.refresh(ctx, data, guild, false, None).await;
        }
    }
    pub async fn voice_update(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        old: Option<&serenity::VoiceState>,
        new: &serenity::VoiceState,
    ) -> Result<(), Error> {
        let Some(guild) = new.guild_id else {
            return Ok(());
        };
        let Some(room) = self.rooms.lock().await.get(&guild).cloned() else {
            return Ok(());
        };
        let me = ctx.cache.current_user().id;
        let before = old.and_then(|v| v.channel_id);
        if before == new.channel_id {
            return Ok(());
        }
        let mut state = room.state.lock().await;
        let Some(mut channel) = state.voice else {
            return Ok(());
        };
        if new.user_id == me {
            let Some(to) = new.channel_id else {
                if before == Some(channel) {
                    drop(state);
                    self.disconnect(ctx, data, guild, "Disconnected").await;
                }
                return Ok(());
            };
            state.voice = Some(to);
            channel = to;
        } else if before != Some(channel) {
            return Ok(());
        }
        let alone = ctx.cache.guild(guild).is_some_and(|g| {
            !g.voice_states.values().any(|v| {
                v.channel_id == Some(channel)
                    && v.user_id != me
                    && !g.members.get(&v.user_id).is_some_and(|m| m.user.bot)
            })
        });
        drop(state);
        if alone {
            self.disconnect(ctx, data, guild, "Everyone left").await;
        }
        Ok(())
    }
}

struct End(oneshot::Sender<(u64, bool)>);
// Songbird handlers may be called repeatedly. Consume only the first terminal event.
#[derive(Clone)]
struct Finished(Arc<std::sync::Mutex<Option<End>>>);
#[serenity::async_trait]
impl EventHandler for Finished {
    async fn act(&self, event: &EventContext<'_>) -> Option<Event> {
        if let EventContext::Track(tracks) = event
            && let Some((state, _)) = tracks.first()
            && let Some(End(notify)) = self.0.lock().unwrap().take()
        {
            let _ = notify.send((
                state.position.as_secs(),
                matches!(state.playing, PlayMode::Errored(_)),
            ));
        }
        Some(Event::Cancel)
    }
}

struct Progress(GuildId);
#[serenity::async_trait]
impl EventHandler for Progress {
    async fn act(&self, event: &EventContext<'_>) -> Option<Event> {
        if let EventContext::Track(tracks) = event
            && let Some((state, _)) = tracks.first()
            && !state.position.is_zero()
        {
            info!(guild=%self.0, position_ms=state.position.as_millis() as u64, "Playback advancing");
        }
        Some(Event::Cancel)
    }
}

async fn play(
    call: &Arc<Mutex<songbird::Call>>,
    input: Input,
    guild: Option<GuildId>,
) -> (TrackHandle, oneshot::Receiver<(u64, bool)>) {
    let (tx, rx) = oneshot::channel();
    let mut track = Track::new(input);
    let finished = Finished(Arc::new(std::sync::Mutex::new(Some(End(tx)))));
    for event in [TrackEvent::End, TrackEvent::Error] {
        track.events.add_event(
            EventData::new(Event::Track(event), finished.clone()),
            Duration::ZERO,
        );
    }
    if let Some(guild) = guild {
        track.events.add_event(
            EventData::new(Event::Delayed(Duration::from_secs(1)), Progress(guild)),
            Duration::ZERO,
        );
    }
    (call.lock().await.play_only(track), rx)
}

async fn connect(
    data: &Data,
    guild: GuildId,
    channel: ChannelId,
) -> Result<Arc<Mutex<songbird::Call>>, Error> {
    let manager = &data.player.voice;
    // current_channel can still be set after a failed join. Ask Songbird to
    // verify the driver connection before handing over the next track.
    let arriving = match manager.get(guild) {
        Some(call) => call.lock().await.current_connection().is_none(),
        None => true,
    };
    let call = manager.join(guild, channel).await?;
    if arriving && data.enabled(guild, "join_sound").await? && data.player.join_file.is_file() {
        let (_, end) = play(&call, File::new(data.player.join_file.clone()).into(), None).await;
        let _ = end.await;
    }
    Ok(call)
}

fn log_title(info: &Info) -> &str {
    // Before resolution the title may just be a pasted, signed link or raw query.
    if info.title == info.webpage_url || info.title.contains("://") || info.title.len() > 512 {
        return "(unavailable)";
    }
    &info.title
}

async fn library_input(
    library: &crate::library::Library,
    guild: GuildId,
    url: &str,
) -> Result<Option<(Info, Input)>, Error> {
    let Some(song) = library.resolve(guild, url) else {
        if url.starts_with("local:") {
            return Err("Library track no longer available".into());
        }
        return Ok(None);
    };
    let input = Input::from(File::new(song.path.clone()))
        .make_playable_async(codecs::get_codec_registry(), codecs::get_probe())
        .await;
    match input {
        Ok(ready) => {
            let info = Info {
                title: song.title.clone(),
                webpage_url: song.id.clone(),
                duration: song.duration,
                ..Default::default()
            };
            info!(%guild, "Playing authorized library copy");
            Ok(Some((info, ready)))
        }
        Err(error) if url.starts_with("local:") => Err(error.into()),
        Err(_) => {
            warn!(%guild, "Library copy is unreadable, trying requested link");
            Ok(None)
        }
    }
}

async fn open(
    data: &Data,
    guild: GuildId,
    item: &Item,
    offset: u64,
    stalled: CancellationToken,
) -> Result<(Info, Input), Error> {
    let url = &item.info.webpage_url;
    let (info, input) = if let Some(audio) = &item.instrumental {
        // Keep the cache lease alive until Songbird closes its file.
        (item.info.clone(), File::new(audio.clone()).into())
    } else {
        // Resolve again at the head of the queue, including individual playlist entries.
        // Never reopen a file at zero while recovering a remote stream mid-song.
        if offset == 0
            && (url.starts_with("local:") || url.contains("://"))
            && let Some(local) = library_input(&data.library, guild, url).await?
        {
            return Ok(local);
        }
        data.media.stream(url, offset, stalled).await?
    };
    let ready = input
        .make_playable_async(codecs::get_codec_registry(), codecs::get_probe())
        .await?;
    Ok((info, ready))
}

async fn loading_post(pending: &mut Option<oneshot::Receiver<Post>>) -> Option<Post> {
    pending.take()?.await.ok()
}

impl Room {
    pub async fn show(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        fresh: bool,
        first: Option<Post>,
    ) -> Result<(), Error> {
        let _serial = self.display.lock().await;
        let (channel, snapshot) = {
            let s = self.state.lock().await;
            (s.text, s.snapshot())
        };
        if let Some(channel) = channel {
            data.panels
                .show(ctx, data, guild, channel, snapshot, fresh, first)
                .await?;
        }
        Ok(())
    }
    pub async fn refresh(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        fresh: bool,
        first: Option<Post>,
    ) {
        if let Err(e) = self.show(ctx, data, guild, fresh, first).await {
            warn!(%guild,%e,"Couldn't publish playback panel");
        }
    }
    pub fn wake(
        self: &Arc<Self>,
        state: &mut State,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        first: Option<oneshot::Receiver<Post>>,
    ) {
        if state.driver.is_some() {
            return;
        }
        if let Some(idle) = state.idle.take() {
            idle.cancel();
        }
        let lifetime = CancellationToken::new();
        state.driver = Some(lifetime.clone());
        let (room, ctx, data) = (self.clone(), ctx.clone(), data.clone());
        tokio::spawn(async move {
            tokio::select! {biased;
                _=lifetime.cancelled()=>{},
                _=room.drive(&ctx,&data,guild,first)=>{},
            }
        });
    }
    async fn drive(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        mut first: Option<oneshot::Receiver<Post>>,
    ) {
        let mut notice = String::new();
        loop {
            let mut s = self.state.lock().await;
            let Some(mut item) = s.queue.pop_front() else {
                s.notice = notice;
                s.driver = None;
                let idle = CancellationToken::new();
                s.idle = Some(idle.clone());
                drop(s);
                self.refresh(ctx, data, guild, false, loading_post(&mut first).await)
                    .await;
                tokio::select! {
                    _=idle.cancelled()=>return,
                    _=tokio::time::sleep(Duration::from_secs(10))=>{}
                }
                let state = self.state.lock().await;
                if !idle.is_cancelled() && !state.busy() && state.voice.is_some() {
                    // Keep the room locked from the idle check until disconnection.
                    // Otherwise a request arriving at the deadline can be discarded.
                    data.player
                        .close(ctx, data, guild, "Disconnected", self, state)
                        .await;
                }
                return;
            };
            let stop = CancellationToken::new();
            let karaoke = item.karaoke();
            s.current = Some(Active {
                info: item.info.clone(),
                requester: item.requester.clone(),
                karaoke,
                lyrics: karaoke,
                handle: None,
                paused: false,
                stop: stop.clone(),
            });
            drop(s);
            let mut offset = 0;
            let mut retried = false;
            let mut fresh = true;
            loop {
                let (voice, text) = {
                    let s = self.state.lock().await;
                    let (Some(voice), Some(text)) = (s.voice, s.text) else {
                        return;
                    };
                    (voice, text)
                };
                let started = Instant::now();
                let stalled = CancellationToken::new();
                let setup = async {
                    tokio::try_join!(
                        async { connect(data, guild, voice).await.map_err(|e| ("voice", e)) },
                        async {
                            open(data, guild, &item, offset, stalled.clone())
                                .await
                                .map_err(|e| ("audio", e))
                        }
                    )
                };
                let result = tokio::select! {biased;
                    _=stop.cancelled()=>break,
                    res=tokio::time::timeout(data.player.timeout,setup)=>res,
                };
                let setup_ms = started.elapsed().as_millis() as u64;
                let (call, (info, input)) = match result {
                    Ok(Ok(v)) => v,
                    failed => {
                        let (stage, reason) = match failed {
                            Ok(Err(("voice", _))) => ("voice", "Couldn't connect to the voice channel. Check Connect and Speak permissions.".to_string()),
                            Ok(Err((stage, e))) if e.is::<crate::media::MediaError>() => (stage, crate::user_error(&e)),
                            Ok(Err((stage, _))) => (stage, "Couldn't open or decode the audio.".into()),
                            _ => ("timeout", "Playback startup timed out.".into()),
                        };
                        warn!(%guild, title=?log_title(&item.info), stage, setup_ms, offset, %reason, "Playback startup failed");
                        notice = if item.info.title.contains("://") {
                            format!("Couldn't play that link. {reason} Skipping.")
                        } else {
                            format!(
                                "Couldn't play **{}**. {reason} Skipping.",
                                item.info.title.chars().take(200).collect::<String>()
                            )
                        };
                        self.state.lock().await.looping = false;
                        break;
                    }
                };
                if stop.is_cancelled() {
                    break;
                }
                item.info = info;
                let (handle, end) = play(&call, input, Some(guild)).await;
                info!(%guild, title=?log_title(&item.info), setup_ms, offset, karaoke, "Audio ready");
                let mut s = self.state.lock().await;
                let Some(active) = s.current.as_mut() else {
                    let _ = handle.stop();
                    return;
                };
                active.info = item.info.clone();
                active.handle = Some(handle.clone());
                active.paused = false;
                let enabled = active.lyrics;
                s.notice = std::mem::take(&mut notice);
                drop(s);
                data.lyrics
                    .start(
                        ctx,
                        data,
                        guild,
                        text,
                        item.info.clone(),
                        handle.clone(),
                        enabled,
                        offset,
                    )
                    .await;
                self.refresh(ctx, data, guild, fresh, loading_post(&mut first).await)
                    .await;
                let (played, error) = tokio::select! {biased;
                    _=stop.cancelled()=>{let _=handle.stop();break;},
                    result=end=>result.unwrap_or((0,true)),
                };
                let elapsed = offset + played;
                let stalled = stalled.is_cancelled();
                let interrupted =
                    stalled || error || item.info.duration.is_some_and(|d| elapsed + 2 < d);
                let mut s = self.state.lock().await;
                let Some(active) = s.current.as_mut() else {
                    return;
                };
                active.handle = None;
                if stop.is_cancelled() {
                    break;
                }
                fresh = false;
                if interrupted {
                    // Never rerun a free-text search to recover a dropped recording.
                    let url = &item.info.webpage_url;
                    let retry = !retried
                        && !karaoke
                        && (url.starts_with("https://") || url.starts_with("http://"));
                    warn!(%guild, title=?log_title(&item.info), elapsed, stalled, error, retry, "Playback interrupted");
                    if retry {
                        offset = elapsed;
                        retried = true;
                        continue;
                    }
                    s.looping = false;
                    notice = "Playback was interrupted. Skipping.".into();
                    break;
                }
                info!(%guild, title=?log_title(&item.info), elapsed, "Playback finished");
                if !s.looping {
                    break;
                }
                retried = false;
                offset = 0;
            }
            if let Some(call) = data.player.voice.get(guild) {
                call.lock().await.stop();
            }
            data.lyrics
                .finish(
                    guild,
                    if stop.is_cancelled() {
                        "Skipped"
                    } else {
                        "Finished"
                    },
                )
                .await;
            self.state.lock().await.current = None;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn linked_copy_plays_without_provider_access_and_stays_in_its_guild() -> Result<(), Error>
    {
        use crate::library::Library;
        let dir = tempfile::tempdir()?;
        let file = dir.path().join("Silence [_hogn0qkYrs].wav");
        let mut wav = b"RIFFd\x1f\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x40\x1f\0\0\x40\x1f\0\0\x01\0\x08\0data\x40\x1f\0\0".to_vec();
        wav.extend([128; 8000]);
        std::fs::write(&file, &wav)?;
        let guild = GuildId::new(1);
        let other = GuildId::new(2);
        let library = Library::load(dir.path().to_owned(), guild).await?;
        let link = "https://www.youtube.com/watch?v=_hogn0qkYrs";
        let (info, input) = library_input(&library, guild, link).await?.unwrap();
        assert_eq!(info.title, "Silence");
        assert_eq!(info.duration, Some(1));
        assert!(info.webpage_url.starts_with("local:"));
        drop(input);
        for url in [
            "https://youtu.be/_hogn0qkYrs?si=example",
            "https://music.youtube.com/watch?list=example&v=_hogn0qkYrs",
        ] {
            assert_eq!(library.resolve(guild, url).unwrap().id, info.webpage_url);
        }
        for url in [
            "https://www.youtube.com/watch?v=_hogn0qkYRS",
            "https://other.example/watch?v=_hogn0qkYrs",
            "https://www.youtube.com/watch?v=_hogn0qkYrs&v=another",
            "https://www.youtube.com/playlist?list=_hogn0qkYrs",
            "https://user:pw@youtu.be/_hogn0qkYrs",
        ] {
            assert!(library.resolve(guild, url).is_none());
        }
        assert!(library.search(other, "Silence").is_empty());
        assert!(library_input(&library, other, link).await?.is_none());
        assert!(
            library_input(&library, other, &info.webpage_url)
                .await
                .is_err()
        );

        std::fs::write(dir.path().join("Duplicate [_hogn0qkYrs].wav"), &wav)?;
        let duplicate = Library::load(dir.path().to_owned(), guild).await?;
        assert!(duplicate.resolve(guild, link).is_none());
        std::fs::remove_file(file)?;
        assert!(library_input(&library, guild, link).await?.is_none());
        assert!(
            library_input(&library, guild, &info.webpage_url)
                .await
                .is_err()
        );
        Ok(())
    }

    #[test]
    fn playback_logs_exclude_unresolved_queries_and_signed_links() {
        let mut info = Info {
            title: "private query".into(),
            webpage_url: "private query".into(),
            ..Default::default()
        };
        assert!(!log_title(&info).contains("private"));
        info.title = "https://example.org/audio?signature=secret".into();
        assert!(!log_title(&info).contains("secret"));
        info.title = "Selected recording".into();
        assert_eq!(log_title(&info), "Selected recording");
    }

    #[test]
    fn disabling_music_leaves_karaoke_preparation_skippable() {
        let music = Arc::new(CancellationToken::new());
        let karaoke = Arc::new(CancellationToken::new());
        let mut state = State {
            loading: Some(music.clone()),
            preparing: Some(karaoke.clone()),
            ..Default::default()
        };
        state.disable(false);
        assert!(music.is_cancelled());
        assert!(!karaoke.is_cancelled());
        state.loading = None;
        assert!(state.skip());
        assert!(karaoke.is_cancelled());
    }

    #[tokio::test]
    async fn guilds_cannot_cancel_each_others_requests() -> Result<(), Error> {
        let player = Player::new(Songbird::serenity())?;
        let a = player.room(GuildId::new(1)).await;
        let b = player.room(GuildId::new(2)).await;
        let token = Arc::new(CancellationToken::new());
        a.state.lock().await.loading = Some(token.clone());
        assert!(!b.state.lock().await.skip());
        assert!(!token.is_cancelled());
        assert!(player.room(GuildId::new(1)).await.state.lock().await.skip());
        assert!(token.is_cancelled());
        Ok(())
    }
}

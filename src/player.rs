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
    pub restored_karaoke: bool,
}
impl Item {
    pub fn karaoke(&self) -> bool {
        self.restored_karaoke || self.instrumental.is_some()
    }
}

pub struct Active {
    pub info: Info,
    pub(crate) requester: String,
    pub(crate) karaoke: bool,
    pub lyrics: bool,
    pub handle: Option<TrackHandle>,
    pub offset: u64,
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
    pub preload: Option<CancellationToken>,
    pub cooldowns: HashMap<UserId, Instant>,
    pub notice: String,
    driver: Option<CancellationToken>,
}
impl State {
    pub fn saved(&self) -> bool {
        self.voice.is_none() && !self.queue.is_empty()
    }

    // Serialize writes under the room lock so older snapshots can't win a race.
    pub async fn persist(&self, data: &Data, guild: GuildId) {
        if let Err(error) = crate::queue_store::save(&data.db, guild, self).await {
            warn!(%guild, %error, "Couldn't save playback queue");
        }
    }
    pub fn pending(&self) -> bool {
        self.preparing.is_some() || self.loading.is_some()
    }
    pub fn busy(&self) -> bool {
        self.current.is_some() || !self.queue.is_empty() || self.pending()
    }
    pub fn skip(&mut self) -> bool {
        self.invalidate_preload();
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
        self.invalidate_preload();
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
            elapsed: active.map_or(0, |a| a.offset),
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
        let mut state = room.state.lock().await;
        state.disable(key == "karaoke");
        state.persist(data, guild).await;
        drop(state);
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
        state.invalidate_preload();
        state.persist(data, guild).await;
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
    let started = Instant::now();
    let manager = &data.player.voice;
    // current_channel can still be set after a failed join. Ask Songbird to
    // verify the driver connection before handing over the next track.
    let arriving = match manager.get(guild) {
        Some(call) => call.lock().await.current_connection().is_none(),
        None => true,
    };
    let joined = manager.join(guild, channel).await;
    info!(%guild, arriving, voice_ms = started.elapsed().as_millis() as u64,
         success = joined.is_ok(), "Voice connection");
    let call = joined?;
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

async fn open(
    data: &Data,
    item: &Item,
    offset: u64,
    stalled: CancellationToken,
) -> Result<(Info, Input), Error> {
    let (info, input) = if let Some(audio) = &item.instrumental {
        // Keep the cache lease alive until Songbird closes its file.
        (item.info.clone(), File::new(audio.clone()).into())
    } else {
        data.media
            .stream(&item.info.webpage_url, offset, stalled)
            .await?
    };
    let ready = input
        .make_playable_async(codecs::get_codec_registry(), codecs::get_probe())
        .await?;
    Ok((info, ready))
}

type Audio = Result<(Info, Input), Error>;

async fn setup_audio(
    data: &Data,
    guild: GuildId,
    item: &Item,
    offset: u64,
    stalled: CancellationToken,
    preload: bool,
) -> Audio {
    let started = Instant::now();
    let result = open(data, item, offset, stalled).await;
    info!(%guild, offset, preload, audio_ms = started.elapsed().as_millis() as u64,
         success = result.is_ok(), "Audio setup");
    result
}

// The driver owns the future, including its input and media worker. It can
// continue polling the same request across the transition without spawning.
struct Preload<'a> {
    audio: std::pin::Pin<Box<dyn Future<Output = Audio> + Send + 'a>>,
    stalled: CancellationToken,
}

impl State {
    pub fn invalidate_preload(&mut self) {
        if let Some(token) = self.preload.take() {
            token.cancel();
        }
    }

    fn preload_front(&mut self) -> Option<(Item, CancellationToken)> {
        let active = self.current.as_ref()?;
        let item = self.queue.front()?;
        if active.paused || active.stop.is_cancelled() || self.looping || item.restored_karaoke {
            return None;
        }
        let next = Item {
            info: item.info.clone(),
            requester: String::new(),
            instrumental: item.instrumental.clone(),
            restored_karaoke: false,
        };
        let token = CancellationToken::new();
        self.preload = Some(token.clone());
        Some((next, token))
    }
}

fn preload_delay(duration: u64, offset: u64, position: Duration) -> Duration {
    Duration::from_secs(duration.saturating_sub(offset).saturating_sub(8)).saturating_sub(position)
}

async fn loading_post(pending: &mut Option<oneshot::Receiver<Post>>) -> Option<Post> {
    pending.take()?.await.ok()
}

impl Room {
    async fn panel_state(&self, tick: bool) -> Option<(ChannelId, Snapshot)> {
        let (channel, mut snapshot, handle) = {
            let s = self.state.lock().await;
            let channel = s.text?;
            let active = s.current.as_ref();
            if tick && !active.is_some_and(|a| !a.paused && !a.stop.is_cancelled()) {
                return None;
            }
            (channel, s.snapshot(), active.and_then(|a| a.handle.clone()))
        };
        if let Some(handle) = handle {
            match handle.get_info().await {
                Ok(state) => snapshot.elapsed += state.position.as_secs(),
                Err(_) if tick => return None,
                Err(_) => {}
            }
        } else if tick {
            return None;
        }
        Some((channel, snapshot))
    }

    fn progress_ticks() -> tokio::time::Interval {
        let period = Duration::from_secs(5);
        let mut ticks = tokio::time::interval_at(tokio::time::Instant::now() + period, period);
        ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        ticks
    }

    async fn update_progress(&self, ctx: &serenity::Context, data: &Data, guild: GuildId) {
        let mut ticks = Self::progress_ticks();
        loop {
            ticks.tick().await;
            let Ok(_serial) = self.display.try_lock() else {
                continue;
            };
            if let Some((channel, snapshot)) = self.panel_state(true).await
                && let Err(error) = data
                    .panels
                    .progress(ctx, data, guild, channel, snapshot)
                    .await
            {
                warn!(%guild, %error, "Couldn't update playback progress");
            }
        }
    }

    pub async fn show(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        fresh: bool,
        first: Option<Post>,
    ) -> Result<(), Error> {
        let _serial = self.display.lock().await;
        if let Some((channel, snapshot)) = self.panel_state(false).await {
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
    async fn prepare_next<'a>(
        &self,
        data: &'a Data,
        guild: GuildId,
        handle: &TrackHandle,
        duration: Option<u64>,
        offset: u64,
        slot: &mut Option<Preload<'a>>,
    ) {
        let Some(duration) = duration.filter(|d| *d > offset) else {
            return;
        };
        while let Ok(state) = handle.get_info().await {
            let delay = preload_delay(duration, offset, state.position);
            if !delay.is_zero() {
                tokio::time::sleep(delay).await;
                continue;
            }
            let candidate = self.state.lock().await.preload_front();
            let Some((next, cancel)) = candidate else {
                // A song may be queued or resumed during the final seconds.
                tokio::time::sleep(Duration::from_secs(1)).await;
                continue;
            };
            let stalled = CancellationToken::new();
            let signal = stalled.clone();
            let pending = slot.insert(Preload {
                audio: Box::pin(
                    async move { setup_audio(data, guild, &next, 0, signal, true).await },
                ),
                stalled,
            });
            tokio::select! { biased;
                _ = cancel.cancelled() => {}
                result = tokio::time::timeout(data.player.timeout, &mut pending.audio) => {
                    match result {
                        Ok(result) => pending.audio = Box::pin(std::future::ready(result)),
                        Err(_) => {
                            warn!(%guild, "Preload failed, using normal startup at transition");
                            *slot = None;
                        }
                    }
                    cancel.cancelled().await;
                }
            }
            *slot = None;
        }
    }
    async fn drive(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        mut first: Option<oneshot::Receiver<Post>>,
    ) {
        let mut preload: Option<Preload<'_>> = None;
        let mut notice = String::new();
        loop {
            let mut s = self.state.lock().await;
            // Claim the slot atomically with the queue head. An invalidation
            // can race the end event even after preparation completed.
            if s.preload.take().is_none() {
                preload = None;
            }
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
                offset: 0,
                paused: false,
                stop: stop.clone(),
            });
            drop(s);
            let mut offset = 0;
            let mut retried = false;
            let mut fresh = true;
            loop {
                if item.restored_karaoke {
                    let prepared = tokio::select! { biased;
                        _ = stop.cancelled() => break,
                        result = data.media.instrumental(&item.info.webpage_url) => result,
                    };
                    let Ok((info, audio)) = prepared else {
                        warn!(%guild, outcome = "restore_failed", "Couldn't restore karaoke");
                        notice = "Couldn't prepare the saved karaoke track. Skipping.".into();
                        self.state.lock().await.looping = false;
                        break;
                    };
                    item.info = info;
                    item.instrumental = Some(audio);
                    item.restored_karaoke = false;
                }
                let (voice, text) = {
                    let s = self.state.lock().await;
                    let (Some(voice), Some(text)) = (s.voice, s.text) else {
                        return;
                    };
                    (voice, text)
                };
                let started = Instant::now();
                let prepared = preload.take();
                let preloaded = prepared.is_some();
                let stalled = prepared
                    .as_ref()
                    .map(|p| p.stalled.clone())
                    .unwrap_or_default();
                let setup = async {
                    tokio::try_join!(
                        async { connect(data, guild, voice).await.map_err(|e| ("voice", e)) },
                        async {
                            match prepared {
                                Some(next) => next.audio.await,
                                None => {
                                    setup_audio(data, guild, &item, offset, stalled.clone(), false)
                                        .await
                                }
                            }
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
                        warn!(%guild, title=?log_title(&item.info), stage, setup_ms, offset, preloaded, outcome = "startup_failed", %reason, "Playback startup failed");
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
                info!(%guild, title=?log_title(&item.info), setup_ms, offset, karaoke, preloaded, "Audio ready");
                let mut s = self.state.lock().await;
                let Some(active) = s.current.as_mut() else {
                    let _ = handle.stop();
                    return;
                };
                active.info = item.info.clone();
                active.handle = Some(handle.clone());
                active.offset = offset;
                active.paused = false;
                let enabled = active.lyrics;
                s.notice = std::mem::take(&mut notice);
                s.persist(data, guild).await;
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
                    _ = self.update_progress(ctx, data, guild), if item.info.duration.unwrap_or(0) > 0 => unreachable!(),
                    _ = async {
                        self.prepare_next(data, guild, &handle, item.info.duration, offset, &mut preload).await;
                        std::future::pending::<()>().await
                    } => unreachable!(),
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
                    warn!(%guild, title=?log_title(&item.info), elapsed, stalled, error, retry,
                         outcome = if retry { "retry" } else { "interrupted" }, "Playback interrupted");
                    s.invalidate_preload();
                    preload = None;
                    if retry {
                        offset = elapsed;
                        retried = true;
                        continue;
                    }
                    s.looping = false;
                    notice = "Playback was interrupted. Skipping.".into();
                    break;
                }
                info!(%guild, title=?log_title(&item.info), elapsed, retried, outcome = "finished", "Playback finished");
                if !s.looping {
                    break;
                }
                s.invalidate_preload();
                preload = None;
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
            let mut s = self.state.lock().await;
            if stop.is_cancelled() {
                info!(%guild, outcome = "skipped", "Playback skipped");
                s.invalidate_preload();
                preload = None;
            }
            s.current = None;
            s.persist(data, guild).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn progress_waits_before_editing() {
        let start = tokio::time::Instant::now();
        let mut ticks = Room::progress_ticks();
        assert_eq!(ticks.period(), Duration::from_secs(5));
        assert!(ticks.tick().await >= start + Duration::from_secs(5));
    }

    #[test]
    fn preload_window_accounts_for_recovery_and_playback_position() {
        assert_eq!(
            preload_delay(180, 120, Duration::from_millis(51500)),
            Duration::from_millis(500)
        );
        assert_eq!(
            preload_delay(180, 120, Duration::from_secs(55)),
            Duration::ZERO
        );
        assert_eq!(preload_delay(5, 0, Duration::ZERO), Duration::ZERO);
    }

    #[test]
    fn skip_discards_prepared_audio_and_blocks_repreparation() {
        let mut state = State {
            current: Some(Active {
                info: Info::default(),
                requester: String::new(),
                karaoke: false,
                lyrics: false,
                handle: None,
                offset: 0,
                paused: false,
                stop: CancellationToken::new(),
            }),
            ..Default::default()
        };
        state.queue.push_back(Item {
            info: Info::default(),
            requester: String::new(),
            instrumental: None,
            restored_karaoke: true,
        });
        assert!(state.preload_front().is_none());
        state.queue.front_mut().unwrap().restored_karaoke = false;
        state.looping = true;
        assert!(state.preload_front().is_none());
        state.looping = false;
        let (_, cancel) = state.preload_front().unwrap();
        assert!(state.skip());
        assert!(cancel.is_cancelled());
        assert!(state.preload_front().is_none());
        assert_eq!(state.queue.len(), 1);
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

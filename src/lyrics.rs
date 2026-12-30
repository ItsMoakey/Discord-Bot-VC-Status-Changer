use crate::{
    Data, Error, Inner,
    media::{Info, LyricData},
    serenity::{self, ChannelId, CreateEmbed, CreateEmbedFooter, GuildId},
    webhooks::Post,
};
use futures::future::OptionFuture;
use songbird::tracks::TrackHandle;
use std::{
    collections::HashMap,
    sync::{Arc, Weak},
    time::Duration,
};
use tokio::{
    sync::{Mutex, mpsc, oneshot},
    task::JoinHandle,
    time::sleep,
};
use tracing::warn;

const UPDATE_INTERVAL: Duration = Duration::from_millis(2100);
const NOT_PLAYING: &str = "Nothing is playing.";
const DISPLAY_ERROR: &str =
    "Couldn't update the lyrics message. Check channel permissions and try again.";

#[derive(Default)]
pub struct Lyrics(Mutex<HashMap<GuildId, Worker>>);

struct Worker {
    song: String,
    tx: mpsc::Sender<Request>,
    task: JoinHandle<()>,
}

struct Clock {
    handle: TrackHandle,
    offset: u64,
}

type Reply<T> = oneshot::Sender<Result<T, Error>>;

enum Request {
    Restart(Clock),
    Toggle(Reply<bool>),
    Control(String, Reply<String>),
    Finish(String),
}

impl Worker {
    async fn finish(self, reason: &str) {
        let _ = self.tx.send(Request::Finish(reason.into())).await;
        if let Err(error) = self.task.await {
            warn!(%error, "Lyrics task stopped unexpectedly");
        }
    }
}

impl Lyrics {
    #[allow(clippy::too_many_arguments)]
    pub async fn start(
        &self,
        ctx: &serenity::Context,
        data: &Data,
        guild: GuildId,
        channel: ChannelId,
        info: Info,
        handle: TrackHandle,
        enabled: bool,
        offset: u64,
    ) {
        let song = if info.webpage_url.is_empty() {
            &info.title
        } else {
            &info.webpage_url
        };
        let clock = Clock { handle, offset };
        let mut workers = self.0.lock().await;
        // A retry or loop replaces the audio source, not the shared lyrics post.
        if let Some(worker) = workers.get(&guild)
            && worker.song == *song
            && !worker.tx.is_closed()
        {
            let tx = worker.tx.clone();
            drop(workers);
            let _ = tx.send(Request::Restart(clock)).await;
            return;
        }
        let session = Session {
            ctx: ctx.clone(),
            data: Arc::downgrade(&data.0),
            channel,
            clock,
            title: escaped(&info.title, 220),
            enabled,
            post: None,
            lyrics: None,
        };
        let (tx, rx) = mpsc::channel(8);
        let worker = Worker {
            song: song.clone(),
            tx,
            task: tokio::spawn(session.run(info, rx)),
        };
        let previous = workers.insert(guild, worker);
        drop(workers);
        if let Some(previous) = previous {
            previous.finish("Finished").await;
        }
    }

    async fn request<T>(
        &self,
        guild: GuildId,
        make: impl FnOnce(Reply<T>) -> Request,
    ) -> Result<T, Error> {
        let tx = self
            .0
            .lock()
            .await
            .get(&guild)
            .ok_or(NOT_PLAYING)?
            .tx
            .clone();
        let (reply, result) = oneshot::channel();
        tx.send(make(reply)).await.map_err(|_| NOT_PLAYING)?;
        result.await.map_err(|_| NOT_PLAYING)?
    }

    pub async fn toggle(&self, guild: GuildId) -> Result<bool, Error> {
        self.request(guild, Request::Toggle).await
    }

    pub async fn control(&self, guild: GuildId, action: &str) -> Result<String, Error> {
        self.request(guild, |reply| Request::Control(action.into(), reply))
            .await
    }

    pub async fn finish(&self, guild: GuildId, reason: &str) {
        let worker = self.0.lock().await.remove(&guild);
        if let Some(worker) = worker {
            worker.finish(reason).await;
        }
    }
}

struct Session {
    ctx: serenity::Context,
    data: Weak<Inner>,
    channel: ChannelId,
    clock: Clock,
    title: String,
    enabled: bool,
    post: Option<Post>,
    lyrics: Option<Display>,
}

impl Session {
    // Only this task writes the post. Lookup can be cancelled without interrupting a webhook send.
    async fn run(mut self, info: Info, mut requests: mpsc::Receiver<Request>) {
        let mut lookup = None;
        if self.enabled {
            self.refresh(true, None).await;
        }
        loop {
            if !self.enabled {
                lookup = None;
            } else if self.lyrics.is_none() && lookup.is_none() {
                let Some(data) = self.data.upgrade() else {
                    return;
                };
                let info = &info;
                lookup = Some(Box::pin(async move { data.media.lyrics(info).await }));
            }
            let ticking = self.enabled && self.lyrics.as_ref().is_some_and(|lyrics| lyrics.live);
            tokio::select! {
                request = requests.recv() => match request {
                    Some(Request::Restart(clock)) => {
                        self.clock = clock;
                        if ticking { self.refresh(false, None).await; }
                    }
                    Some(Request::Toggle(reply)) => {
                        self.enabled = !self.enabled;
                        let result = self.show(true, None).await;
                        if result.is_err() { self.enabled = !self.enabled; }
                        let _ = reply.send(result.map(|_| self.enabled));
                    }
                    Some(Request::Control(action, reply)) => {
                        let _ = reply.send(self.control(&action).await);
                    }
                    Some(Request::Finish(reason)) => {
                        drop(lookup);
                        if self.post.is_some() { self.refresh(true, Some(&reason)).await; }
                        return;
                    }
                    None => return,
                },
                Some(result) = OptionFuture::from(lookup.as_mut()) => {
                    lookup = None;
                    self.lyrics = Some(match result {
                        Ok(data) => Display::new(data),
                        Err(error) => {
                            warn!(%error, "Lyrics lookup failed");
                            Display {
                                status: "Lyrics lookup was unavailable. Playback will continue without lyrics.".into(),
                                ..Display::default()
                            }
                        }
                    });
                    self.refresh(true, None).await;
                }
                _ = sleep(UPDATE_INTERVAL), if ticking => self.refresh(false, None).await,
            }
        }
    }

    async fn control(&mut self, action: &str) -> Result<String, Error> {
        if !self.enabled {
            return Err("Lyrics are off. Use /lyrics to enable them first.".into());
        }
        let lyrics = self
            .lyrics
            .as_mut()
            .ok_or("Still looking up lyrics. Try again shortly.")?;
        let previous = (lyrics.live, lyrics.page);
        let text = lyrics.change(action)?;
        if let Err(error) = self.show(true, None).await {
            if let Some(lyrics) = &mut self.lyrics {
                (lyrics.live, lyrics.page) = previous;
            }
            return Err(error);
        }
        Ok(text)
    }

    async fn refresh(&mut self, force: bool, reason: Option<&str>) {
        if let Err(error) = self.show(force, reason).await {
            warn!(%error, channel = %self.channel, "Lyrics refresh failed");
        }
    }

    async fn show(&mut self, force: bool, reason: Option<&str>) -> Result<(), Error> {
        let mut cursor = 0;
        if let Some(lyrics) = &self.lyrics {
            cursor = lyrics.cursor;
            if self.enabled
                && lyrics.live
                && reason.is_none()
                && let Ok(state) = self.clock.handle.get_info().await
            {
                cursor = lyrics.at(self.clock.offset, state.position);
            }
            if !force && cursor == lyrics.cursor && self.post.is_some() {
                return Ok(());
            }
        }
        let embed = self.embed(cursor, reason);
        let rows = if reason.is_some() {
            vec![]
        } else {
            crate::panels::controls()
        };
        let data = self.data.upgrade().ok_or(NOT_PLAYING)?;
        let result = match self.post {
            Some(post) => data.webhooks.edit(&self.ctx, &post, embed, rows).await,
            None => data
                .webhooks
                .send(&self.ctx, self.channel, embed, rows)
                .await
                .map(|post| self.post = Some(post)),
        };
        if let Err(error) = result {
            warn!(%error, channel = %self.channel, "Couldn't publish lyrics");
            return Err(DISPLAY_ERROR.into());
        }
        if let Some(lyrics) = &mut self.lyrics {
            lyrics.cursor = cursor;
        }
        Ok(())
    }

    fn embed(&self, cursor: usize, reason: Option<&str>) -> CreateEmbed {
        let mut embed = CreateEmbed::new().title(&self.title).color(0x8e44ad);
        let mut footer = reason.unwrap_or("Playing").to_owned();
        if !self.enabled && reason.is_none() {
            footer.push_str(" · Lyrics off");
        }
        footer.push_str(" · LRCLIB");
        embed = match &self.lyrics {
            _ if !self.enabled => embed.description("Lyrics are off. Use /lyrics to enable them."),
            None if reason.is_some() => {
                embed.description("Playback ended before lyrics were available.")
            }
            None => embed.description("Looking up lyrics…"),
            Some(lyrics) if lyrics.live => {
                let [previous, current, next] = lyrics.window(cursor);
                embed
                    .field("Previous", previous, false)
                    .field("Sing", current, false)
                    .field("Next", next, false)
            }
            Some(lyrics) if !lyrics.pages.is_empty() => {
                footer.push_str(&format!(
                    " · Page {}/{} · unsynchronized browsing",
                    lyrics.page + 1,
                    lyrics.pages.len()
                ));
                embed.description(&lyrics.pages[lyrics.page])
            }
            Some(lyrics) => embed.description(&lyrics.status),
        };
        embed.footer(CreateEmbedFooter::new(footer))
    }
}

#[derive(Default)]
struct Display {
    synced: Vec<(f64, String)>,
    pages: Vec<String>,
    status: String,
    live: bool,
    page: usize,
    // Number of lines whose timestamps have passed; zero means the intro.
    cursor: usize,
}

impl Display {
    fn new(data: LyricData) -> Self {
        Self {
            live: !data.synced.is_empty(),
            synced: data
                .synced
                .into_iter()
                .map(|(time, text)| (time, escaped(&text, 900)))
                .collect(),
            pages: lyric_pages(&data.plain),
            status: data.status,
            ..Self::default()
        }
    }

    fn at(&self, offset: u64, position: Duration) -> usize {
        let elapsed = Duration::from_secs(offset)
            .saturating_add(position)
            .as_secs_f64();
        self.synced.partition_point(|(time, _)| *time <= elapsed)
    }

    fn window(&self, cursor: usize) -> [&str; 3] {
        let line = |index: usize| {
            self.synced
                .get(index)
                .map(|(_, text)| text.as_str())
                .filter(|text| !text.is_empty())
                .unwrap_or("-")
        };
        [
            cursor.checked_sub(2).map(line).unwrap_or("-"),
            cursor
                .checked_sub(1)
                .map(line)
                .unwrap_or("Waiting for the first lyric…"),
            line(cursor),
        ]
    }

    fn change(&mut self, action: &str) -> Result<String, Error> {
        match action {
            "live" if self.synced.is_empty() => {
                return Err("Synchronized lyrics aren't available for this song.".into());
            }
            "live" => {
                self.live = true;
                return Ok("Showing live lyrics.".into());
            }
            _ if self.pages.is_empty() => {
                return Err("No full lyrics are available for this song.".into());
            }
            "full" => self.live = false,
            "previous" | "next" if self.live => {
                return Err("Choose Full lyrics before browsing pages.".into());
            }
            "previous" if self.page > 0 => self.page -= 1,
            "previous" => return Err("Already on the first page.".into()),
            "next" if self.page + 1 < self.pages.len() => self.page += 1,
            "next" => return Err("Already on the last page.".into()),
            _ => return Err("Unknown lyrics action.".into()),
        }
        Ok(format!(
            "Showing lyrics page {}/{}.",
            self.page + 1,
            self.pages.len()
        ))
    }
}

// Count UTF-16 units and keep markdown escapes and mention breaks inside each chunk.
fn chunks(text: &str, limit: usize) -> impl Iterator<Item = (String, usize)> + '_ {
    let mut chars = text.chars().peekable();
    std::iter::from_fn(move || {
        chars.peek()?;
        let mut chunk = String::new();
        let mut size = 0;
        while let Some(&c) = chars.peek() {
            let escape = matches!(c, '\\' | '*' | '_' | '`' | '~' | '|' | '[' | '>' | '#');
            let width = c.len_utf16() + usize::from(escape || c == '@');
            if size + width > limit {
                break;
            }
            if escape {
                chunk.push('\\');
            }
            chunk.push(c);
            if c == '@' {
                chunk.push('\u{200b}');
            }
            size += width;
            chars.next();
        }
        Some((chunk, size))
    })
}

fn escaped(text: &str, limit: usize) -> String {
    chunks(text, limit)
        .next()
        .map(|(text, _)| text)
        .unwrap_or_default()
}

fn lyric_pages(text: &str) -> Vec<String> {
    let mut pages = Vec::new();
    let mut page = String::new();
    let (mut count, mut size) = (0, 0);
    for line in text.lines() {
        for (chunk, width) in chunks(if line.is_empty() { "\u{200b}" } else { line }, 900) {
            if count == 12 || size + width + 1 > 3000 {
                pages.push(std::mem::take(&mut page));
                (count, size) = (0, 0);
            }
            if count == 0 {
                page = chunk;
            } else {
                page.push('\n');
                page.push_str(&chunk);
            }
            count += 1;
            size += width + 1;
        }
    }
    if count > 0 {
        pages.push(page);
    }
    pages
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clock_handles_intro_equal_timestamps_retry_and_loop() {
        let display = Display {
            synced: vec![
                (1.0, "one".into()),
                (9.5, "two".into()),
                (9.5, "three".into()),
            ],
            ..Display::default()
        };
        let at = |offset, ms| display.window(display.at(offset, Duration::from_millis(ms)));
        assert_eq!(at(0, 999), ["-", "Waiting for the first lyric…", "one"]);
        assert_eq!(at(0, 1000), ["-", "one", "two"]);
        assert_eq!(at(9, 500), ["two", "three", "-"]);
        assert_eq!(at(0, 0), at(0, 999));
    }

    #[test]
    fn full_browsing_is_bounded_and_survives_live_mode() {
        let mut display = Display {
            live: true,
            synced: vec![(0.0, "intro".into())],
            pages: lyric_pages(&"line\n".repeat(13)),
            ..Display::default()
        };
        assert!(display.change("next").is_err());
        display.change("full").unwrap();
        assert!(display.change("previous").is_err());
        display.change("next").unwrap();
        assert!(display.change("next").is_err());
        display.change("live").unwrap();
        display.change("full").unwrap();
        assert_eq!(display.pages[display.page], "line");
    }

    #[test]
    fn paging_preserves_unicode_blank_lines_and_escaped_pairs() {
        let raw = format!(
            "{}*\n\n@everyone\n{}",
            "a".repeat(899),
            "\u{10437}".repeat(1800)
        );
        let pages = lyric_pages(&raw);
        assert!(pages[0].contains("\n\\*\n\u{200b}\n@\u{200b}everyone"));
        assert_eq!(
            pages
                .iter()
                .map(|page| page.matches('\u{10437}').count())
                .sum::<usize>(),
            1800
        );
        for page in pages {
            assert!(page.encode_utf16().count() <= 3000);
            assert!(page.lines().all(|line| line.encode_utf16().count() <= 900));
        }
    }
}

use crate::{Error, serenity};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use songbird::input::{
    AsyncAdapterStream, AsyncMediaSource, AudioStream, Input, LiveInput, core::io::ReadOnlySource,
};
use std::{
    collections::HashMap,
    env, fmt,
    io::{self, Read, SeekFrom},
    path::{Path, PathBuf},
    pin::Pin,
    process::Stdio,
    sync::{
        Arc, Mutex,
        atomic::{AtomicU64, Ordering},
    },
    task::{Context, Poll},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncSeek, AsyncWriteExt, BufReader, ReadBuf},
    process::{Child, ChildStdin, ChildStdout, Command},
    sync::{OwnedSemaphorePermit, Semaphore, mpsc, oneshot},
    time::timeout,
};
use tokio_util::sync::CancellationToken;

const READ_TIMEOUT: Duration = Duration::from_secs(15);
const MAX_LINE: usize = 1024 * 1024;
const UNAVAILABLE: &str = "The media worker isn't available. Ask the bot owner to check RUST_MEDIA_PYTHON and the Python media dependencies.";
const BUSY: &str = "Media is busy. Please try again shortly.";

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
pub struct Info {
    pub title: String,
    pub webpage_url: String,
    pub duration: Option<u64>,
    pub artist: Option<String>,
    pub track: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
pub struct LyricData {
    pub synced: Vec<(f64, String)>,
    pub plain: String,
    pub status: String,
}

#[derive(Debug)]
pub struct MediaError(String);

impl fmt::Display for MediaError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for MediaError {}

fn unavailable() -> MediaError {
    MediaError(UNAVAILABLE.into())
}

// An allowlist also keeps unrelated service credentials out of FFmpeg and model workers.
fn worker_command() -> Command {
    let python = env::var_os("RUST_MEDIA_PYTHON")
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "python".into());
    let mut cmd = Command::new(python);
    cmd.args(["-X", "utf8", "-m", "cogs.media_worker"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .env_clear();
    for name in [
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "VIRTUAL_ENV",
        "XDG_CACHE_HOME",
        "LD_LIBRARY_PATH",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "DENO_DIR",
        "CUDA_PATH",
        "CUDA_VISIBLE_DEVICES",
        "HIP_VISIBLE_DEVICES",
        "ROCR_VISIBLE_DEVICES",
        "TORCH_HOME",
        "YOUTUBE_COOKIE_FILE",
        "KARAOKE_CONCURRENCY",
        "KARAOKE_CACHE_MB",
        "KARAOKE_MAX_SECONDS",
        "KARAOKE_MODEL_DIR",
        "KARAOKE_BACKEND",
        "KARAOKE_DEVICE",
        "KARAOKE_CPU_THREADS",
        "KARAOKE_SHIFTS",
        "KARAOKE_OVERLAP",
    ] {
        if let Some(value) = env::var_os(name) {
            cmd.env(name, value);
        }
    }
    cmd
}

type Process = (Child, ChildStdin, ChildStdout);

fn spawn(stream: bool) -> Result<Process, MediaError> {
    let mut cmd = worker_command();
    if stream {
        cmd.arg("stream");
    }
    let mut child = cmd.spawn().map_err(|_| unavailable())?;
    let stdin = child.stdin.take().ok_or_else(unavailable)?;
    let stdout = child.stdout.take().ok_or_else(unavailable)?;
    Ok((child, stdin, stdout))
}

async fn reap(mut child: Child) {
    // EOF requests graceful cleanup of FFmpeg, separation children and temporary files.
    if timeout(Duration::from_secs(3), child.wait()).await.is_err() {
        let _ = child.kill().await;
    }
}

fn encode(id: u64, request: &mut Value) -> Result<Vec<u8>, MediaError> {
    request["id"] = id.into();
    let mut line = serde_json::to_vec(request).map_err(|_| unavailable())?;
    if line.len() >= MAX_LINE {
        return Err(MediaError("That media request is too long.".into()));
    }
    line.push(b'\n');
    Ok(line)
}

#[derive(Deserialize)]
struct Reply {
    id: u64,
    result: Value,
    error: Option<String>,
}

impl Reply {
    fn decode<T: DeserializeOwned>(self) -> Result<T, MediaError> {
        if let Some(message) = self.error {
            return Err(MediaError(message));
        }
        serde_json::from_value(self.result).map_err(|_| unavailable())
    }
}

enum Message {
    Call(u64, Vec<u8>, oneshot::Sender<Reply>),
    Cancel(u64, Option<OwnedSemaphorePermit>),
}

type Sender = mpsc::UnboundedSender<Message>;

// Read and write independently. An outstanding large lyric response must never block
// consumption of a cancellation or another request on the opposite pipe.
fn start_worker() -> Result<Sender, MediaError> {
    let (child, mut stdin, stdout) = spawn(false)?;
    let (tx, mut rx) = mpsc::unbounded_channel();
    tokio::spawn(async move {
        let pending = Mutex::new(HashMap::<u64, oneshot::Sender<Reply>>::new());
        let read = async {
            let mut lines = BufReader::new(stdout).lines();
            while let Ok(Some(line)) = lines.next_line().await {
                let Ok(reply) = serde_json::from_str::<Reply>(&line) else {
                    break;
                };
                if let Some(channel) = pending.lock().unwrap().remove(&reply.id) {
                    let _ = channel.send(reply);
                }
            }
        };
        let write = async {
            while let Some(message) = rx.recv().await {
                let result = match message {
                    Message::Call(id, bytes, reply) => {
                        pending.lock().unwrap().insert(id, reply);
                        stdin.write_all(&bytes).await
                    }
                    Message::Cancel(id, _slot) => {
                        pending.lock().unwrap().remove(&id);
                        stdin
                            .write_all(format!("{{\"op\":\"cancel\",\"id\":{id}}}\n").as_bytes())
                            .await
                    }
                };
                if result.is_err() {
                    break;
                }
            }
        };
        tokio::select! { _ = read => {}, _ = write => {} }
        drop(rx);
        drop(stdin);
        drop(pending);
        reap(child).await;
    });
    Ok(tx)
}

// The slot travels with a cancelled request through the writer, so cancellations
// cannot pile up behind a stalled worker. Only completed file leases outlive slots.
struct Ticket {
    id: u64,
    tx: Option<Sender>,
    slot: Option<OwnedSemaphorePermit>,
}

impl Drop for Ticket {
    fn drop(&mut self) {
        if let Some(tx) = self.tx.take() {
            let _ = tx.send(Message::Cancel(self.id, self.slot.take()));
        }
    }
}

struct Lease {
    path: PathBuf,
    _ticket: Ticket,
}

#[derive(Clone)]
pub struct Instrumental(Arc<Lease>);

impl AsRef<Path> for Instrumental {
    fn as_ref(&self) -> &Path {
        &self.0.path
    }
}

// A standby imports the Python modules, then waits for its only request. The
// task owns the process until checkout, so expiry can't kill a playing track.
type Standby = oneshot::Sender<oneshot::Sender<Process>>;

fn standby(lifetime: Duration) -> Standby {
    let (send, receive) = oneshot::channel::<oneshot::Sender<Process>>();
    tokio::spawn(async move {
        let Ok((mut child, stdin, stdout)) = spawn(true) else {
            return;
        };
        tokio::select! {
            _ = child.wait() => return,
            result = timeout(lifetime, receive) => {
                if let Ok(Ok(checkout)) = result {
                    let _ = checkout.send((child, stdin, stdout));
                    return;
                }
            }
        }
        drop(stdin);
        reap(child).await;
    });
    send
}

const STANDBY_LIFETIME: Duration = Duration::from_secs(300);

#[derive(Deserialize)]
struct StreamReply {
    #[serde(flatten)]
    reply: Reply,
    provider_ms: u64,
    ffmpeg_ms: u64,
}

pub struct Media {
    worker: Mutex<Sender>,
    next_id: AtomicU64,
    requests: Arc<Semaphore>,
    starting: Semaphore,
    spare: Mutex<Option<Standby>>,
}

impl Media {
    pub async fn new() -> Result<Self, Error> {
        let media = Self {
            worker: Mutex::new(start_worker()?),
            next_id: AtomicU64::new(1),
            requests: Arc::new(Semaphore::new(64)),
            starting: Semaphore::new(4),
            spare: Mutex::new(Some(standby(STANDBY_LIFETIME))),
        };
        timeout(
            Duration::from_secs(15),
            media.call::<bool>(json!({"op": "ping"})),
        )
        .await
        .map_err(|_| unavailable())??;
        Ok(media)
    }

    async fn dispatch<T: DeserializeOwned>(
        &self,
        mut request: Value,
    ) -> Result<(T, Ticket), Error> {
        let slot = self
            .requests
            .clone()
            .try_acquire_owned()
            .map_err(|_| MediaError(BUSY.into()))?;
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let mut ticket = Ticket {
            id,
            tx: None,
            slot: Some(slot),
        };
        // Only a lost IPC channel is replayable. A provider refusal is a complete
        // response, and must never trigger another lookup.
        for attempt in 0..2 {
            let bytes = encode(id, &mut request)?;
            let tx = {
                let mut current = self.worker.lock().unwrap();
                if current.is_closed() {
                    *current = start_worker()?;
                }
                current.clone()
            };
            let (reply, response) = oneshot::channel();
            if tx.send(Message::Call(id, bytes, reply)).is_ok() {
                ticket.tx = Some(tx);
                if let Ok(response) = response.await {
                    let data = response.decode()?;
                    ticket.slot = None;
                    return Ok((data, ticket));
                }
                ticket.tx = None;
            }
            if attempt == 0 {
                tracing::warn!(
                    id,
                    "Media worker disconnected before replying, restarting request"
                );
            }
        }
        Err(unavailable().into())
    }

    async fn call<T: DeserializeOwned>(&self, request: Value) -> Result<T, Error> {
        let (data, mut ticket) = self.dispatch(request).await?;
        ticket.tx = None;
        Ok(data)
    }

    fn warm_stream(&self) {
        let mut spare = self.spare.lock().unwrap();
        if spare.as_ref().is_none_or(Standby::is_closed) {
            *spare = Some(standby(STANDBY_LIFETIME));
        }
    }

    pub async fn search(
        &self,
        user: u64,
        query: &str,
    ) -> Result<Vec<serenity::AutocompleteChoice>, Error> {
        if query.trim().len() >= 2 {
            self.warm_stream();
        }
        self.call(json!({"op": "search", "user": user, "query":query}))
            .await
    }

    pub async fn tracks(&self, query: &str) -> Result<Vec<Info>, Error> {
        self.warm_stream();
        self.call(json!({"op": "tracks", "query":query})).await
    }

    pub async fn lyrics(&self, info: &Info) -> Result<LyricData, Error> {
        self.call(json!({"op":"lyrics", "info":info})).await
    }

    pub async fn instrumental(&self, query: &str) -> Result<(Info, Instrumental), Error> {
        #[derive(Deserialize)]
        struct Prepared {
            info: Info,
            path: PathBuf,
        }
        let (prepared, ticket) = self
            .dispatch::<Prepared>(json!({"op":"instrumental", "query":query}))
            .await?;
        Ok((
            prepared.info,
            Instrumental(Arc::new(Lease {
                path: prepared.path,
                _ticket: ticket,
            })),
        ))
    }

    pub async fn stream(
        &self,
        query: &str,
        offset: u64,
        stalled: CancellationToken,
    ) -> Result<(Info, Input), Error> {
        let _slot = self.starting.acquire().await.map_err(|_| unavailable())?;
        let bytes = encode(0, &mut json!({"query":query, "offset":offset}))?;
        let spare = self.spare.lock().unwrap().take();
        let warmed = match spare {
            Some(sender) if !sender.is_closed() => {
                let (checkout, process) = oneshot::channel();
                let _ = sender.send(checkout);
                process.await.ok()
            }
            _ => None,
        };
        let worker = match warmed {
            Some(worker) => worker,
            None => spawn(true)?,
        };
        self.warm_stream();
        if let Some(stream) = Self::stream_once(worker, &bytes, stalled.clone()).await? {
            return Ok(stream);
        }
        tracing::warn!(
            offset,
            "Stream worker exited before audio setup, retrying once"
        );
        Self::stream_once(spawn(true)?, &bytes, stalled)
            .await?
            .ok_or_else(|| unavailable().into())
    }

    async fn stream_once(
        (mut child, mut stdin, stdout): Process,
        bytes: &[u8],
        stalled: CancellationToken,
    ) -> Result<Option<(Info, Input)>, Error> {
        if let Err(error) = stdin.write_all(bytes).await {
            if error.kind() == io::ErrorKind::BrokenPipe {
                return Ok(None);
            }
            return Err(unavailable().into());
        }
        let (stop, dropped) = oneshot::channel();
        tokio::spawn(async move {
            tokio::select! {
                _ = child.wait() => return,
                _ = dropped => {}
            }
            drop(stdin);
            reap(child).await;
        });
        // Preserve any DCA bytes already read alongside the metadata line.
        let mut reader = BufReader::new(stdout);
        let mut header = Vec::new();
        (&mut reader)
            .take(MAX_LINE as u64)
            .read_until(b'\n', &mut header)
            .await
            .map_err(|_| unavailable())?;
        if !header.ends_with(b"\n") {
            if header.len() >= MAX_LINE {
                return Err(unavailable().into());
            }
            return Ok(None);
        }
        let response: StreamReply = serde_json::from_slice(&header).map_err(|_| unavailable())?;
        tracing::info!(
            provider_ms = response.provider_ms,
            ffmpeg_ms = response.ffmpeg_ms,
            success = response.reply.error.is_none(),
            "Audio startup"
        );
        let info = response.reply.decode()?;
        let source = Playback {
            reader: AsyncAdapterStream::new(
                Box::new(Pipe::new(reader, stalled, READ_TIMEOUT)),
                64 * 1024,
            ),
            _stop: stop,
        };
        let stream = AudioStream {
            input: Box::new(ReadOnlySource::new(source))
                as Box<dyn songbird::input::core::io::MediaSource>,
        };
        Ok(Some((info, Input::Live(LiveInput::Raw(stream), None))))
    }
}

// Keep cancellation on the synchronous (Songbird) side, not in the adapter's
// background task, which may be blocked waiting for more bytes from FFmpeg.
struct Playback {
    reader: AsyncAdapterStream,
    _stop: oneshot::Sender<()>,
}

impl Read for Playback {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        self.reader.read(buf)
    }
}

// Time only pending reads. A paused player can leave a full pipe untouched indefinitely.
struct Pipe<R> {
    reader: R,
    stalled: CancellationToken,
    limit: Duration,
    deadline: Pin<Box<tokio::time::Sleep>>,
    pending: bool,
}

impl<R> Pipe<R> {
    fn new(reader: R, stalled: CancellationToken, limit: Duration) -> Self {
        Self {
            reader,
            stalled,
            limit,
            deadline: Box::pin(tokio::time::sleep(limit)),
            pending: false,
        }
    }
}

impl<R: AsyncRead + Unpin> AsyncRead for Pipe<R> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        if self.stalled.is_cancelled() {
            return Poll::Ready(Ok(()));
        }
        if let Poll::Ready(result) = Pin::new(&mut self.reader).poll_read(cx, buf) {
            self.pending = false;
            return Poll::Ready(result);
        }
        if !self.pending {
            let deadline = tokio::time::Instant::now() + self.limit;
            self.deadline.as_mut().reset(deadline);
            self.pending = true;
        }
        if self.deadline.as_mut().poll(cx).is_pending() {
            return Poll::Pending;
        }
        // EOF releases the synchronous Songbird reader. Mark even unknown-length
        // streams as interrupted so the queue can recover instead of hanging.
        self.stalled.cancel();
        Poll::Ready(Ok(()))
    }
}

impl<R> AsyncSeek for Pipe<R> {
    fn start_seek(self: Pin<&mut Self>, _: SeekFrom) -> io::Result<()> {
        Err(io::ErrorKind::Unsupported.into())
    }

    fn poll_complete(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<io::Result<u64>> {
        Poll::Ready(Err(io::ErrorKind::Unsupported.into()))
    }
}

#[poise::async_trait]
impl AsyncMediaSource for Pipe<BufReader<ChildStdout>> {
    fn is_seekable(&self) -> bool {
        false
    }
    async fn byte_len(&self) -> Option<u64> {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn stalled_pipe_ends_but_pauses_and_clean_eof_are_not_failures() -> io::Result<()> {
        let (mut writer, reader) = tokio::io::duplex(8);
        let stalled = CancellationToken::new();
        let mut pipe = Pipe::new(reader, stalled.clone(), Duration::from_millis(10));
        writer.write_all(b"a").await?;
        assert_eq!(pipe.read_u8().await?, b'a');
        tokio::time::sleep(Duration::from_millis(20)).await;
        writer.write_all(b"b").await?;
        assert_eq!(pipe.read_u8().await?, b'b');
        assert!(!stalled.is_cancelled());
        assert_eq!(
            timeout(Duration::from_secs(1), pipe.read(&mut [0])).await??,
            0
        );
        assert!(stalled.is_cancelled());
        writer.write_all(b"c").await?;
        assert_eq!(pipe.read(&mut [0]).await?, 0);

        let normal = CancellationToken::new();
        let mut pipe = Pipe::new(tokio::io::empty(), normal.clone(), READ_TIMEOUT);
        assert_eq!(pipe.read(&mut [0]).await?, 0);
        assert!(!normal.is_cancelled());
        Ok(())
    }

    #[tokio::test]
    async fn standby_expires_or_serves_one_request() -> Result<(), Error> {
        let mut expired = standby(Duration::ZERO);
        timeout(Duration::from_secs(5), expired.closed()).await?;

        let (checkout, process) = oneshot::channel();
        assert!(standby(STANDBY_LIFETIME).send(checkout).is_ok());
        let bytes = encode(0, &mut json!({"query":"file:///private", "offset":0}))?;
        let result = timeout(
            Duration::from_secs(15),
            Media::stream_once(process.await?, &bytes, CancellationToken::new()),
        )
        .await?;
        assert!(result.is_err_and(|error| error.to_string().contains("public HTTP")));
        Ok(())
    }

    #[tokio::test]
    async fn worker_rejects_private_links_and_still_accepts_plain_queries() -> Result<(), Error> {
        let media = Media::new().await?;
        for query in [
            "local:abandoned-track",
            "file:///etc/passwd",
            "http://127.0.0.1/private",
            "../join.mp3",
        ] {
            let error = media.tracks(query).await.unwrap_err();
            assert!(error.to_string().contains("public HTTP"));
        }
        let tracks = media.tracks("my way").await?;
        assert_eq!(tracks.len(), 1);
        assert_eq!(tracks[0].webpage_url, "my way");
        assert!(
            media
                .search(12, "https://youtu.be/_hogn0qkYrs")
                .await?
                .is_empty()
        );
        Ok(())
    }

    #[tokio::test]
    async fn songbird_reads_the_workers_opus_frames_without_a_discord_connection()
    -> Result<(), Error> {
        use songbird::input::codecs;
        // Generate silent 20 ms packets locally. No provider or Discord access.
        let python = env::var_os("RUST_MEDIA_PYTHON")
            .filter(|p| !p.is_empty())
            .unwrap_or_else(|| "python".into());
        let result = Command::new(python)
            .args([
                "-c",
                r#"import sys
from cogs.media_worker import pump
packet = bytes.fromhex('f8fffe')
class Silence:
    def __init__(self): self.frames = 50
    def read(self):
        self.frames -= 1
        return packet if self.frames > 0 else b''
pump(sys.stdout.buffer, Silence(), packet)"#,
            ])
            .output()
            .await?;
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        let input = Input::from(result.stdout)
            .make_playable_async(codecs::get_codec_registry(), codecs::get_probe())
            .await?;
        let Input::Live(LiveInput::Parsed(mut stream), _) = input else {
            panic!("Unparsed audio");
        };
        for _ in 0..50 {
            assert_eq!(
                stream.format.next_packet()?.data.as_ref(),
                &[0xf8, 0xff, 0xfe]
            );
        }
        Ok(())
    }

    fn test_media() -> (Media, mpsc::UnboundedReceiver<Message>) {
        let (tx, rx) = mpsc::unbounded_channel();
        (
            Media {
                worker: Mutex::new(tx),
                next_id: AtomicU64::new(1),
                requests: Arc::new(Semaphore::new(1)),
                starting: Semaphore::new(1),
                spare: Mutex::new(None),
            },
            rx,
        )
    }

    #[tokio::test]
    async fn worker_loss_replays_the_same_queue_request_on_a_fresh_process() -> Result<(), Error> {
        let (media, mut messages) = test_media();
        let mut request = std::pin::pin!(media.tracks("selected song"));
        assert!(futures::poll!(&mut request).is_pending());
        let Message::Call(_, _, reply) = messages.recv().await.unwrap() else {
            panic!()
        };
        drop(messages);
        drop(reply);
        let tracks = timeout(Duration::from_secs(15), request).await??;
        assert_eq!(tracks.len(), 1);
        assert_eq!(tracks[0].webpage_url, "selected song");
        assert_eq!(media.requests.available_permits(), 1);
        Ok(())
    }

    #[tokio::test]
    async fn cancellation_keeps_capacity_until_delivered() {
        let (media, mut messages) = test_media();
        let request = media.tracks("song");
        {
            let mut request = std::pin::pin!(request);
            assert!(futures::poll!(&mut request).is_pending());
        }
        let Message::Call(id, _, _reply) = messages.recv().await.unwrap() else {
            panic!()
        };
        assert_eq!(media.requests.available_permits(), 0);
        let Message::Cancel(cancelled, slot) = messages.recv().await.unwrap() else {
            panic!()
        };
        assert_eq!(cancelled, id);
        drop(slot);
        assert_eq!(media.requests.available_permits(), 1);
    }

    #[tokio::test]
    async fn only_the_last_clone_releases_a_prepared_file() {
        let (media, mut messages) = test_media();
        let mut request = std::pin::pin!(media.instrumental("song"));
        assert!(futures::poll!(&mut request).is_pending());
        let Message::Call(id, _, reply) = messages.recv().await.unwrap() else {
            panic!()
        };
        assert!(
            reply
                .send(Reply {
                    id,
                    error: None,
                    result: json!({"info":Info::default(), "path":"instrumental.opus"})
                })
                .is_ok()
        );
        let (_, original) = request.await.unwrap();
        let queued = original.clone();
        drop(original);
        assert_eq!(media.requests.available_permits(), 1);
        assert!(messages.try_recv().is_err());
        drop(queued);
        assert!(
            matches!(messages.try_recv(), Ok(Message::Cancel(released, None)) if released == id)
        );
    }
}

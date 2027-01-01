# Running Market Pliers

[Back to the showcase](README.md) · [Discord](#discord) · [Install](#install) · [Configuration](#configuration) · [Karaoke](#karaoke) · [Operations](#operations)

Rust runs the Discord connection, voice playback and queues. Python workers handle search, media extraction, lyrics and vocal separation. Start only the Rust executable. It launches the workers itself.

## Discord

1. Create an application and bot in the [Discord Developer Portal](https://discord.com/developers/applications). On the **Bot** page, enable **Server Members Intent** and **Message Content Intent**. The gateway requests both even if Instagram previews are disabled.
2. Install the application in your server with the `bot` and `applications.commands` scopes. Give it **View Channels** and the permissions below where needed.
3. Use a separate application and database for testing. Never run two gateways with the same token.

| Feature | Bot permissions |
| --- | --- |
| Public messages, player, lyrics and previews | Send Messages, Embed Links, Manage Webhooks. For threads, grant Send Messages in Threads and Manage Webhooks on the parent channel. |
| Voice playback | Connect, Speak |
| Voice channel statuses | Manage Channels |
| Hide the original Instagram preview | Manage Messages |

The bot reuses a webhook named **VC Bot** per channel. It doesn't save webhook credentials in the database.

## Install

Install stable [Rust](https://rustup.rs/), CMake, a C/C++ toolchain, Python 3.11 and FFmpeg with libopus. Put `ffmpeg` and `ffprobe` on PATH. For YouTube extraction, install a JavaScript runtime supported by yt-dlp, such as Deno. Run commands from the repository root.

**Linux or macOS**

```sh
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp -n .env.example .env
```

**Windows (PowerShell)**

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

For vocal removal, use one of the [karaoke environments](#karaoke) instead of the base environment. The other features don't need the model dependencies.

## Configuration

Edit `.env` using [`.env.example`](.env.example) as a reference. Don't commit it. Environment variables set by your service take precedence.

| Variable | Value |
| --- | --- |
| `RUST_DISCORD_TOKEN` | Required. Use the token from the Bot page. |
| `RUST_MEDIA_PYTHON` | `python` works in the activated environment. For a service, use the absolute interpreter path shown by `python -c "import sys; print(sys.executable)"`. |
| `DEV_GUILD_ID` | Your test server ID. Leave blank for global registration of shared commands. |
| `RUST_DATABASE` | Defaults to `market-pliers.sqlite3`. Use a persistent, writable directory for the database and SQLite sidecar files. |
| `EMBED_DOMAIN` | Defaults to `oginstagram.com`. To use another proxy, supply just the hostname. |
| `JOIN_SOUND_FILE` | Defaults to `join.mp3` in the working directory. Use `/joinsound` to toggle it per server. |
| `MAX_QUEUE_SIZE` | 100 waiting tracks per server. A playlist must fit in the remaining space. |
| `REQUEST_COOLDOWN` | 3 seconds per user per server. Set to `0` to disable. |
| `PLAYBACK_START_TIMEOUT` | 20 seconds for voice connection and audio startup. |

### First run

Before accepting user links, apply the [network restrictions](#operations) below. With the chosen Python environment active, run:

```sh
cargo test --locked
cargo run --locked --release
```

Wait for command sync and **Connected to Discord**. Open `/features` in the test server, join a voice channel and try `/play` with a public recording you have permission to stream. Check `/queue` and `/leave`. If commands are missing, check the installation scopes and `DEV_GUILD_ID`. If voice connects without audio, check the worker interpreter, FFmpeg and the provider error in the logs.

### Moving from the Python gateway

The last standalone Python bot and its installation instructions are archived at [python-final](https://github.com/ItsMoakey/Discord-Bot-VC-Status-Changer/tree/python-final).

Stop `vc_status_bot.py` before switching the same bot to Rust. Back up the existing JSON files and keep their paths configured on first launch. Rust imports settings, VC emoji assignments and playback panel references into SQLite. It doesn't write changes back to the JSON files. Keep the same `RUST_DATABASE` path across upgrades.

### Playback and recovery

- Autocomplete sends partial queries to YouTube Music. It caches up to 48 searches for 30 seconds. Selecting a suggestion keeps that recording's video ID.
- Playlist requests take up to 50 entries. A video URL with `&list=` selects the video alone. For known durations, preparation of the next track can begin eight seconds before the current song ends.
- Temporary lookup errors and lost worker replies get one retry. After a 15-second stalled read or an unexpected interruption, the player can retry the same online recording once at the elapsed position. Provider restrictions can still prevent playback.
- SQLite stores the current track and waiting queue, including source references and requester names, not audio. After a restart, check `/queue`, join voice and use `/resume` to restart the interrupted recording from the beginning. `/leave` discards the saved queue. The bot won't rejoin automatically.

### Optional YouTube sign-in

By default the bot stays signed out. If YouTube repeatedly rejects playback, you can set `YOUTUBE_COOKIE_FILE` to an absolute path outside the repository and restart the bot. Use a [YouTube-only Netscape export](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies) from a dedicated account. The file grants access to the session. Keep it private, grant the service read-only access, and never paste it in chat or commit it. YouTube may expire the session or suspend the account.

Requests from any server can trigger the fallback. Searches and playlists stay anonymous. For `/play` and `/karaoke`, the bot can retry a selected video after a sign-in challenge or when anonymous streams fail. It accepts only matching public or unlisted videos without an adult rating from that retry. YouTube can still refuse playback. Clear the setting and restart to disable the fallback.

## Karaoke

`/karaoke <url or search>` selects the song and audio source the same way as `/play`. Instead of playing that source directly, it decodes it for vocal removal. Live streams, upcoming media, and playlists aren't supported; a video link with a playlist parameter still selects just that video.

The bot reuses a cached instrumental when available. Otherwise it removes vocals with **`mdx`** (default, `UVR-MDX-NET-Inst_Main.onnx`) or **`demucs`** (`htdemucs`), as selected by `KARAOKE_BACKEND`. Only use audio you have permission to download and process.

MDX is recommended when preparation speed matters. Demucs is not obsolete: it can separate some songs more cleanly, so both setups remain supported. Neither engine guarantees artifact-free audio.

`KARAOKE_DEVICE=auto` selects `cuda` when the installed PyTorch build reports an available CUDA/ROCm device, otherwise `cpu`. Set `cpu` to force CPU, or `cuda` to require a compatible GPU; an unavailable explicitly requested GPU fails with an explanation rather than silently using CPU. The selected engine, device, PyTorch build, and HIP version are recorded in the preparation worker log. Neither engine uses Vulkan.

A CPU-only PyTorch build cannot use a GPU, even when Vulkan or another application's GPU runtime works. Use the GPU setup below to install a compatible CUDA or ROCm build for your hardware.

Demucs preparation speed can be tuned without editing code (these settings do not affect MDX):

- `KARAOKE_SHIFTS=1` and `KARAOKE_OVERLAP=0.25` preserve Demucs's standard settings.
- For faster preparation, try `KARAOKE_SHIFTS=0` and `KARAOKE_OVERLAP=0.1`. This skips random-shift augmentation and reduces repeated work at segment boundaries, but can worsen separation quality or transitions. Speed gains depend on the hardware and track.
- Shifts must be a non-negative integer; overlap must be at least `0` and less than `1`. More shifts or overlap generally mean more processing.

Set these in `.env` (or the service/container environment) and restart the bot. Existing service environment variables take precedence over `.env`. Both engines still process the whole track before playback starts. Demucs's `--two-stems` combines its four estimated sources; MDX uses a model trained for two stems. The engines can produce different vocal bleed and musical artifacts, so compare representative songs before choosing one.

- LRCLIB lookup runs in the background. `/lyrics` toggles the display. Use `/lyrics action:full`, `previous`, `next` or `live` to change the shared view. Missing lyrics don't stop playback. Failed vocal separation never substitutes the original vocal track.
- Separation can take several minutes on CPU. The first run downloads model weights and needs internet access, disk space, and RAM. `KARAOKE_MAX_SECONDS` (default 600) limits both reported and decoded duration. Overlong songs are rejected, not trimmed. Each server can have one pending request. Up to `KARAOKE_CONCURRENCY` jobs (default 2) run across servers, and simultaneous requests for the same song share work. Set this to `1` if two models won't fit in RAM or GPU memory. `KARAOKE_CPU_THREADS` caps PyTorch CPU threads per job; by default each worker uses half the available cores, up to four.
- Separated tracks are stored as Opus so repeats and loops don't re-encode them. `KARAOKE_CACHE_MB` sets the temporary reuse limit in MiB (default `256`; `0` disables reuse). Older cached tracks are evicted first; queued and playing tracks keep their files until finished. The cache resets on restart, but model weights remain cached.

### MDX (default)

Use a separate **64-bit Python 3.11** environment. Keep any working Demucs environment available if you want to compare results or switch engines:

```bash
python3.11 -m venv .venv-mdx
source .venv-mdx/bin/activate
python -m pip install --upgrade pip
```

On Windows use `py -3.11 -m venv .venv-mdx`, then `.\.venv-mdx\Scripts\Activate.ps1`.

1. Install FFmpeg and put `ffmpeg` and `ffprobe` on PATH. If pip needs to build `diffq` (an audio-separator dependency), install a C/C++ compiler and development headers matching your Python interpreter first. Minimal Linux systems may also need their OpenMP runtime (`libgomp1` on Debian/Ubuntu).
2. For **GPU inference**, first install a vendor-matched **PyTorch 2.12.0 / torchvision 0.27.0 / torchaudio** stack using the [PyTorch](https://pytorch.org/get-started/previous-versions/) or [ROCm](https://rocm.docs.amd.com/projects/ai-ecosystem/en/latest/frameworks/pytorch/install.html) instructions for your GPU and OS. The requirements accept torchaudio 2.11.x or 2.12.x because vendor bundles can use different version numbering; use the version supplied with that PyTorch build. Select your actual GPU target if the vendor uses target-specific extras. Do not install the Demucs CPU/GPU requirements in this environment.
3. Install the bot and MDX dependencies:

   ```bash
   python -m pip install -r requirements.txt -r requirements-karaoke-mdx.txt
   python -m pip check
   ```

   For **CPU inference**, omit step 2; pip installs the default PyTorch packages. The `audio-separator[cpu]` extra supplies ONNX loading/conversion dependencies, **not** the inference device: this worker deliberately converts the model to native PyTorch and verifies its device. An ONNX Runtime warning about a missing CUDA provider does not describe this native inference path. Fixed-statistics BatchNorm layers use torchvision's equivalent inference-only implementation, avoiding runtime BatchNorm kernel compilation.

   MDX requests mixed-precision autocast on GPU and uses full precision on CPU; the effective precision is logged. This is separate from Demucs's shifts/overlap tuning.

4. Set the following in `.env`:

   ```dotenv
   KARAOKE_BACKEND=mdx
   KARAOKE_DEVICE=cuda
   ```

   Use `cpu` instead of `cuda` for CPU-only use, or `auto` for automatic selection. The model downloads on first use and is cached under `~/.cache/discord-vc-bot/models`; set `KARAOKE_MODEL_DIR` to put that cache elsewhere.
5. Set `RUST_MEDIA_PYTHON` to this environment's interpreter and follow [First run](#first-run). Try a short `/karaoke` request. Model downloads and GPU kernel compilation can make the first run slower.

### Demucs

Use a **64-bit Python 3.11** environment for karaoke: the pinned dependencies do not support Python 3.14. Set `KARAOKE_BACKEND=demucs` in `.env`. Install FFmpeg on PATH, then on Windows:

```powershell
py -3.11 -m venv .venv-karaoke
.\.venv-karaoke\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-karaoke.txt
python -c "import sys; print(sys.executable)"
```

On other platforms, create the environment with `python3.11 -m venv .venv-karaoke` and activate it with `source .venv-karaoke/bin/activate`. Install both requirements files in the same environment used to run the bot. The optional dependency file is not needed for normal music, VC statuses, or Instagram embeds.

Set `RUST_MEDIA_PYTHON` to the interpreter path printed above, then follow [First run](#first-run).

#### Demucs GPU acceleration (CUDA or ROCm)

Create a separate **64-bit Python 3.11** environment for GPU karaoke rather than upgrading a working environment in place:

```bash
python3.11 -m venv .venv-gpu
source .venv-gpu/bin/activate
python -m pip install --upgrade pip
```

On Windows, create it with `py -3.11 -m venv .venv-gpu` and activate it with `.\.venv-gpu\Scripts\Activate.ps1`.

1. Install the GPU driver and a matching **PyTorch 2.11.0 / torchaudio 2.11.0** pair using the instructions for your platform:
   - **NVIDIA:** select the CUDA build compatible with your driver from the [PyTorch installation instructions](https://pytorch.org/get-started/previous-versions/).
   - **AMD:** check your GPU and operating system against the [ROCm support matrix](https://rocm.docs.amd.com/en/latest/compatibility/compatibility-matrix.html), then follow the [ROCm PyTorch installation instructions](https://rocm.docs.amd.com/projects/ai-ecosystem/en/latest/frameworks/pytorch/install.html). If the package distribution uses GPU-target extras, select the target reported by your hardware; do not copy another GPU's architecture or use an architecture override.
2. Install the matching CPU TorchCodec wheel for audio file I/O, then the bot's GPU dependencies:

   ```bash
   python -m pip install --index-url https://download.pytorch.org/whl/cpu torchcodec==0.11.0
   python -m pip install -r requirements.txt -r requirements-karaoke-gpu.txt
   python -m pip check
   ```

   Use `requirements-karaoke-gpu.txt` **instead of** `requirements-karaoke.txt`; their PyTorch versions must not be mixed. Install the vendor's PyTorch build first: the generic requirements file does not choose a GPU backend or install a GPU driver. Vendor suffixes such as `+rocm...` satisfy the base version pins. TorchCodec's CPU wheel handles file I/O only; it does not move model inference to the CPU.
3. Install FFmpeg with shared libraries. Both `ffmpeg` and `ffprobe` must be on PATH, and TorchCodec must be able to load the FFmpeg shared libraries. If using a custom FFmpeg distribution, configure its binary and library search paths for your platform. Minimal Linux installations may also need their distribution's OpenMP runtime package, such as `libgomp1` on Debian/Ubuntu.
4. Verify GPU discovery in the same environment that will run the bot:

   ```bash
   python -c "import torch; assert torch.cuda.is_available(), 'No compatible GPU available'; print(torch.__version__, torch.version.hip, torch.cuda.get_device_properties(0))"
   ```

5. Set `KARAOKE_DEVICE=cuda` and point `RUST_MEDIA_PYTHON` at this environment's interpreter. Restart the Rust bot. PyTorch uses the `cuda` API name for both NVIDIA CUDA and AMD ROCm/HIP devices.

For a background service or container, use this environment's Python interpreter and provide the same device setting, FFmpeg paths, library paths, and GPU access permissions. Shell activation alone does not configure a service. Keep the previous environment and service configuration available for rollback.

GPU availability does not guarantee every model operation is supported. Test a short `/karaoke` request to verify separation, WAV export, and voice playback before processing longer tracks. No Vulkan inference backend is provided.

## Operations

Build with `cargo build --locked --release`. Run `target/release/market-pliers` (`market-pliers.exe` on Windows) from the repository root so it can find `cogs`, the Python workers and `join.mp3`. The binary alone isn't a complete installation.

Use a dedicated, non-root account with read-only access to code and dependencies. Keep the database, model caches and temporary audio in writable locations. Grant GPU device access if needed. Set the working directory, interpreter, PATH and environment in the service manager. Enable startup at boot and restart on failure.

Apply an outbound firewall to the service user, including its subprocesses. Block loopback, host addresses, private networks, link-local and reserved ranges for IPv4 and IPv6. Allow DNS only to your resolver on port 53 if needed. This is required because FFmpeg follows redirects, resolves names and fetches playlist segments independently of the Python URL checks.

Logs separate local command processing from Discord response time, provider lookup, FFmpeg startup and voice connection. `Audio ready` means the track was handed to the player. `Playback advancing` confirms the playback clock moved. Neither measures sound at a listener's device.

Check `Playback resources` before restarting. Wait for voice, queued tracks and pending jobs to reach zero. Use service-level CPU and memory accounting to include the Python workers and FFmpeg.
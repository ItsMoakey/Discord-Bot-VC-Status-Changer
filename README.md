### Discord bot with VC emoji statuses, Instagram embeds, music, and karaoke.

### Rust version (`rust-rewrite`)

The Rust bot uses Serenity and Poise for Discord, Songbird for voice, and SQLite for server settings. It runs the existing Python media tools as workers for search, stream selection, lyrics and karaoke. It doesn't need a second Discord connection for those workers.

1. Install stable Rust, CMake, a C/C++ compiler, Python 3.11 or newer and FFmpeg with libopus. Install `requirements.txt` and the karaoke backend you want as described below.
2. Use a separate Discord application for testing. Enable the same intents and permissions as the Python version. Put its token in `RUST_DISCORD_TOKEN`, set `DEV_GUILD_ID` to your test server and set `RUST_MEDIA_PYTHON` to the Python executable with the dependencies installed. Without `DEV_GUILD_ID`, commands register globally, except for the slowmode allowlist. Don't run two gateways with the same token.
3. From the repository root run `cargo test --locked` and `cargo run --locked --release`. Use the same outbound network restrictions as for the Python deployment.
4. On first start, Rust imports the configured JSON settings, VC emojis, slowmode assignments and playback panel references into `market-pliers.sqlite3` (`RUST_DATABASE`). It doesn't write changes back to Python's JSON files. Use a separate database for testing.

The Rust bot saves the current track and queue in SQLite, including requester names and source references, not audio. After a restart, use `/queue` to review the saved songs. Join voice and use `/resume` to restart the interrupted song from the beginning, or `/leave` to clear the queue. The bot won't rejoin on its own. Karaoke instrumentals are prepared again as needed.

Autocomplete keeps up to 48 recent searches in memory for 30 seconds. For songs with a known length, the bot can start preparing the next track eight seconds before the end. Server logs time command acknowledgements, autocomplete, voice connections, media lookups and audio startup separately.

The Rust player shows the current recording, requester and queue status. **Show commands** opens a private guide with clickable slash commands. Use `/controls` to move the player, `/lyrics` to toggle lyrics, and `/lyrics action:live`, `full`, `previous` or `next` to change the view. All playback actions use commands. The private `/features` settings panel still has admin toggles.

If a media worker exits before replying, the bot retries the request once. Failed loading or queue announcements don't stop playback. Use `/queue` to check what was accepted. Temporary search and playlist lookup failures get one retry within the startup deadline. If a stream stops sending audio for 15 seconds, the player tries to resume the same recording once, then moves on. It won't substitute a different recording if the provider requires sign-in. The server logs show command names, resolved titles, startup times, playback progress and failure reasons.

`/play` streams online audio without storing a music collection. `/karaoke` needs temporary disk space to separate vocals. Set `KARAOKE_CACHE_MB=0` to discard instrumentals after use instead of keeping them for repeat requests.

### Python version and shared features

For the bot hosted by ItsMoakey: [Terms of Service](https://bot.itsmoakey.net/terms.html) and [Privacy Policy](https://bot.itsmoakey.net/privacy.html). The static pages are in `site/vc-status-bot/`.

- To use, create a bot in the Discord Developer Portal, invite it to your server with the "Manage Channels" permission, and set its token as an environment variable named `DISCORD_TOKEN` (or put it in a `.env` file, see `.env.example`).
Users can set their own emoji with the `/vcadd` command, and optionally specify another user if they have the "Manage Channels" permission. Emojis can be either custom server emojis (e.g. `<:thonkang:219069250692841473>`) or any unicode emoji (e.g. `🐸`). When a user joins a voice channel, the bot will update the channel's status to show the assigned emojis of all users currently in that channel. If no one in the channel has an assigned emoji, it will show a default emoji (which is currently blank but can be customized). If everyone in the channel has their emoji removed, it will clear the status entirely. Bots count too: use `/vcadd` and pick the bot as the user to give it an emoji, and it shows in the status while it's in the channel.

- The bot needs the "Manage Channels" permission to update voice channel statuses, and users need that permission to set emojis for others or to manually refresh statuses.
- Other commands: `/vcdelete`, `/vclist`, `/vcstatus <channel>` (manual refresh), `/vctoggle` (pause/resume updates for the VC you're in).
- Emoji edits and `/vctoggle` pauses apply only in this server and survive restarts. Both are stored in `vc_emojis.json` (override with `VC_EMOJI_FILE`). Assignments from older flat files remain read-only defaults. Changing or removing one in a server won't affect other servers.

### Feature toggles

Use `/features` to see this server's settings. Members with **Manage Server** get private on/off buttons for each system. `/toggle system:<system> enabled:False` disables a system, `enabled:True` enables it, or omitting `enabled` flips its setting. Buttons and slash commands share the same permission checks and saved settings.

The choices are **Voice channel statuses**, **Instagram embeds**, **Music**, **Karaoke**, and **Join sound**. All start enabled and are saved independently per server in `feature_settings.json`; set `FEATURE_SETTINGS_FILE` to change its path.

- Music and karaoke are independent: disabling music stops/removes normal tracks, but karaoke and its shared playback controls still work. Disabling karaoke cancels preparation and stops/removes karaoke tracks without removing normal music.
- Disabling Instagram stops new embed replies. Disabling VC statuses clears automatically managed statuses and stops updates; enabling it refreshes them. Channels paused with `/vctoggle` are left alone.
- `/vctoggle` remains a per-channel pause, while `/toggle` affects the whole server. `/joinsound` still works for members with **Manage Channels** and changes the same saved join-sound setting.
- Existing `join_sound_settings.json` preferences are imported when the feature settings file is first created. If the old location was customized, keep `JOIN_SOUND_SETTINGS_FILE` set for that first launch; subsequent changes use only the new feature settings file.


### Selective slowmode

Servers `1565395374619758602` and `920854867235450990` are enabled by default. Members with **Timeout Members** can use:

- `/slowmode name:@Alex timeinseconds:30` to set or update Alex's cooldown. Choose 1 to 21,600 seconds (6 hours).
- `/unslowmode name:@Alex` to remove it.

Each member has one timer across the server, including threads. The first message goes through. Until the timer expires, the bot deletes new messages and replies without extending the wait. Messages may appear briefly. The bot doesn't send DMs or post warnings when it deletes a message. The bot needs **View Channel** and **Manage Messages** wherever it should enforce the limit. This doesn't change Discord's channel slowmode. Moderators can't target bots, other administrators, the owner, or members at or above their role. Moderators and owners can test on themselves until `/unslowmode` or restart, but can't change their own moderator-assigned limits. The owner can manage lower-ranked moderators.

Edit `slowmode_guilds.json` next to `vc_status_bot.py` and restart to change which servers have the commands. Set a server ID to `false` and restart before removing its entry so Discord clears the commands. Assignments are saved by server and member ID in `slowmode.json` (`SLOWMODE_FILE` overrides the path). Stop the bot before editing assignments by hand. Restarting resets the running timers, not the assignments.

### Instagram embeds

Instagram links no longer embed in Discord, so when someone posts an Instagram post, reel, or share link the bot publishes the proxy link through a reusable webhook (default proxy `fxinstagram.com`) and hides the original empty preview.

- Enable **Message Content Intent** for the bot in the Developer Portal (Bot → Privileged Gateway Intents), otherwise it can't see links.
- Give the bot **Send Messages**, **Embed Links**, **Manage Webhooks**, and **Manage Messages** (the latter is only needed to hide the original preview).
- Set `EMBED_DOMAIN` to use a different or self-hosted proxy, e.g. `EMBED_DOMAIN=ig.example.com`.
- Wrap a link in `<...>` to stop the bot from embedding it.

### Public messages and buttons

Public playback updates, lyrics for normal music and karaoke, karaoke preparation, and Instagram previews use a reusable bot-owned webhook per channel. Messages display the bot's actual server name and avatar; the underlying integration is named **VC Bot** for discovery. Give the bot **Manage Webhooks** in each channel where these features are used (on the parent channel for threads). Webhook credentials are not written to settings files. Missing access produces an actionable private error instead of silently reverting to normal bot messages.

Reusable webhooks do not have interaction tokens' 15-minute expiry. Private errors, queue queries, and administrative confirmations remain private interaction responses.


### Music

Plays audio from YouTube, SoundCloud and other sites supported by yt-dlp, with a per-server queue.

Type at least two characters in `/play` or `/karaoke` to see up to ten YouTube Music matches, like `My Way - Frank Sinatra [04:35]`. Pick one to request that recording, or submit your own search or link. Suggestions send partial searches to YouTube Music as you type. The playback panel’s input forms accept text and links without autocomplete.

| Command | What it does |
|---|---|
| `/play <url or search>` | Play or queue a song. A playlist link (YouTube `/playlist?list=...`, SoundCloud sets) queues the first 50 songs; a video link with `&list=` on it plays just that video |
| `/karaoke <url or search>` | Remove vocals from the selected song and queue it with synced or paginated lyrics |
| `/controls` | Post a playback panel with Play, Karaoke, Queue, Pause/Resume, Skip, Loop, Shuffle, Lyrics, Leave, and Bring controls here |
| `/move <position> [to]` | Move a song already in the queue to position 1 (next up), or to `to` |
| `/pause` / `/resume` | Pause or resume |
| `/skip` | Skip a playing or loading song. If nothing else is playing, cancel pending karaoke. |
| `/leave` | End playback, clear the queue, and disconnect |
| `/queue` | Show the queue |
| `/nowplaying` | Show the current song |
| `/loop` | Toggle looping the current song |
| `/shuffle` | Shuffle the queue |
| `/joinsound [enabled]` | Toggle the arrival clip for this server, or explicitly set on/off (Manage Channels required) |

- Give the bot **Connect** and **Speak**.
- When a new song starts, the bot posts fresh playback controls at the bottom of the playback text channel, then removes the old panel and any loading message. Repeating the same song with Loop updates the panel in place. The ten buttons use short 3/3/3/1 rows, with Bring controls here on its own row. Buttons survive a bot restart and resolve current server state rather than a stale track. Playback-changing controls require being in the bot's voice channel; Queue is readable server-wide. Play/Karaoke open an input form and recheck feature/voice permissions when submitted.
- The canonical panel's channel/message IDs are saved in `playback_panels.json` (override with `PLAYBACK_PANEL_FILE`) so the bot can remove the previous panel when it posts controls after a restart. This contains no webhook credentials; queues themselves still reset on restart.
- **Bring controls here** (on playback and active lyrics messages) posts fresh controls at the bottom of chat, then deletes the previous controls. It also removes an old panel used after a restart; lyric messages themselves are not deleted. If posting fails, the old controls remain available. `/controls` does the same without needing to scroll to a button.
- Install [FFmpeg](https://ffmpeg.org/) with `libopus` and keep yt-dlp updated (`pip install -U yt-dlp`), since YouTube changes often.
- `/play` streams audio directly. The first lookup runs alongside voice connection and the optional arrival clip. Queued requests show the submitted link or search words until their turn. If YouTube denies a stream, the bot tries alternate direct links for the same video and refreshes them up to twice within the shared startup budget (`PLAYBACK_START_TIMEOUT`, default 20 seconds). If a stream errors or ends more than two seconds early, the bot tries once to reopen it at the last played position. Some sources don't support seeking. An unexpected end without an error can't be detected if the duration is unknown.
- Each server can queue up to `MAX_QUEUE_SIZE` waiting songs (default 100). Playlists that don't fit are rejected as a whole. `/play` and `/karaoke` share a per-member cooldown in each server (`REQUEST_COOLDOWN`, default 3 seconds, `0` disables it). Playback controls aren't rate limited by this setting.
- Use search words or public HTTP(S) links without credentials. Local paths, private addresses and other protocols are rejected. Also restrict outbound traffic at the host level as described under Setup.
- **Lyrics** on the playback webhook toggles lyrics for the current song independently of vocal removal. Each normal `/play` song starts with lyrics **off**; each karaoke song starts with lyrics **on**. Turning lyrics on for normal music looks them up without downloading or separating audio, and live lyrics use the song's current playback position. Turning them off stops display updates without stopping audio; turning them back on reuses the lyrics webhook message. The **Full lyrics / Live lyrics** toggle and page buttons remain on that message.
- The bot leaves when everyone else leaves the channel or a few seconds after the music ends (`IDLE_LEAVE_SECONDS` in `cogs/player.py`). Pending requests keep it connected. Queues are in memory and reset on restart.

#### Optional YouTube sign-in

By default the bot stays signed out. If YouTube repeatedly rejects playback, you can set `YOUTUBE_COOKIE_FILE` to an absolute path outside the repository and restart the bot. Use a [YouTube-only Netscape export](https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies) from a dedicated account. The file grants access to the session. Keep it private, grant the service read-only access, and never paste it in chat or commit it. YouTube may expire the session or suspend the account.

Requests from any server can trigger the fallback. Searches and playlists stay anonymous. For `/play` and `/karaoke`, the bot can retry a selected video after a sign-in challenge or when anonymous streams fail. It accepts only matching public or unlisted videos without an adult rating from that retry. YouTube can still refuse playback. Clear the setting and restart to disable the fallback.

#### Join sound

When `/play` first connects the bot to voice, it plays your local audio clip before starting music. Adding songs or moving an existing connection does not replay the clip or interrupt the current song.

1. Put a short audio file named `join.mp3` in the folder you run the bot from. MP3, WAV, Ogg, and other FFmpeg-supported formats work; for a different name or location, set `JOIN_SOUND_FILE` in `.env` and restart the bot.
2. Join sounds are enabled by default. Use `/joinsound` to toggle them for the current server, or `/joinsound enabled:False` / `/joinsound enabled:True` to explicitly turn them off/on. Requires **Manage Channels**. Changes apply to future joins, not a clip already playing.
3. The toggle is saved with the other features in `feature_settings.json` and survives bot restarts and voice disconnects. Set `FEATURE_SETTINGS_FILE` to change the storage path. Relative audio/settings paths are resolved from the folder you run the bot from.

The clip requires FFmpeg, **Connect**, and **Speak**—no Soundboard permission or Discord sound ID. A missing clip or playback-start failure is logged and music continues without the announcement. Keep the clip short: the first song waits for it to finish.

### Karaoke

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

- LRCLIB lookup runs in the background and doesn't delay playback. Compatible timestamped lyrics follow the audio packet clock, so pausing freezes progress. Updates are paced roughly two seconds apart. Different recordings or video intros can still cause timing differences.
- If usable synchronization is unavailable, normal lyrics are shown with **Previous** and **Next** page buttons. A different-duration recording may supply plain lyrics, but not its timestamps. Synced songs also have a **Full lyrics** browsing button. These are shared controls: changing the page changes it for everyone.
- If no matching lyrics are found or the lyrics service is unavailable, audio still plays with an explanatory message. Vocal-separation failure never falls back to the original vocal audio.
- Discord cannot force clients to scroll. Lyrics advance inside one durable webhook message instead, without a 15-minute handoff. Finished sessions disable their lyric controls.
- Separation can take several minutes on CPU. The first run downloads model weights and needs internet access, disk space, and RAM. `KARAOKE_MAX_SECONDS` (default 600) limits both reported and decoded duration. Overlong songs are rejected, not trimmed. Each server can have one pending request. Up to `KARAOKE_CONCURRENCY` jobs (default 2) run across servers, and simultaneous requests for the same song share work. Set this to `1` if two models won't fit in RAM or GPU memory. `KARAOKE_CPU_THREADS` caps PyTorch CPU threads per job; by default each worker uses half the available cores, up to four.
- Separated tracks are stored as Opus so repeats and loops don't re-encode them. `KARAOKE_CACHE_MB` sets the temporary reuse limit in MiB (default `256`; `0` disables reuse). Older cached tracks are evicted first; queued and playing tracks keep their files until finished. The cache resets on restart, but model weights remain cached.

#### Setup 1: MDX (recommended default)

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
5. Start with this environment's interpreter: `python vc_status_bot.py`. Test a short `/karaoke` request before a full track. GPU kernel compilation and model downloads can make the first request slower.

To switch to Demucs, stop the bot, set `KARAOKE_BACKEND=demucs`, and start it with the Demucs environment's interpreter. For services/containers, change the interpreter, environment, FFmpeg paths, and GPU permissions in the server configuration too; do not edit repository source. Keep tokens, local settings, model weights, and environments out of Git. A fresh clone needs the selected dependency setup, your `.env`, and these server-side runtime settings—not machine-specific code changes.



#### Setup 2: Demucs (supported quality alternative)

Use a **64-bit Python 3.11** environment for karaoke: the pinned dependencies do not support Python 3.14. Set `KARAOKE_BACKEND=demucs` in `.env`. Install FFmpeg on PATH, then on Windows:

```powershell
py -3.11 -m venv .venv-karaoke
.\.venv-karaoke\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-karaoke.txt
python vc_status_bot.py
```

On other platforms, create the environment with `python3.11 -m venv .venv-karaoke` and activate it with `source .venv-karaoke/bin/activate`. Install both requirements files in the same environment used to run the bot. The optional dependency file is not needed for normal music, VC statuses, or Instagram embeds.

##### Demucs GPU acceleration (CUDA or ROCm)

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

5. Set `KARAOKE_DEVICE=cuda` in `.env` to require GPU inference, then start the bot with `python vc_status_bot.py`. PyTorch uses the `cuda` API name for both NVIDIA CUDA and AMD ROCm/HIP devices.

For a background service or container, use this environment's Python interpreter and provide the same device setting, FFmpeg paths, library paths, and GPU access permissions. Shell activation alone does not configure a service. Keep the previous environment and service configuration available for rollback.

GPU availability does not guarantee every model operation is supported. Test a short `/karaoke` request to verify separation, WAV export, and voice playback before processing longer tracks. No Vulkan inference backend is provided.

### Setup

The Discord voice dependencies are pinned as a tested pair (`discord.py 2.7.1` and `davey 0.1.0`). With `davey 0.2.0`, live testing found that DAVE negotiation never became ready and playback was silent despite valid PCM and outgoing UDP packets. Keep the pair pinned when reinstalling.

Use Python 3.11 or later. Run the bot as a dedicated, non-root user with read-only access to the code and dependencies. Keep settings, model caches and temporary audio in writable locations. On GPU hosts, grant the service access to the required device groups.

Apply an outbound firewall to the service user, including its subprocesses. Block loopback, host addresses, private networks, link-local and reserved ranges for IPv4 and IPv6. Allow DNS only to your resolver on port 53 if needed. This is required because FFmpeg follows redirects, resolves names and fetches playlist segments independently of the Python URL checks.

Logs include startup times, failures, resume positions and karaoke wait and preparation times. Every five minutes the bot logs voice connections, queued tracks, pending requests, cached webhook count, CPU time and, on Linux, peak process memory. On systemd, use CPU and memory accounting to include active worker processes.

1. In the Developer Portal, enable the **Server Members Intent** and **Message Content Intent**.
2. Invite the bot with the `bot` and `applications.commands` scopes and the permissions above (View Channels, Send Messages, Embed Links, Manage Webhooks, Manage Messages, Manage Channels, Connect, Speak).
3. Install and run:

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env             # then put your token in .env
python vc_status_bot.py
```

Set `DEV_GUILD_ID` in `.env` while testing so slash commands appear instantly instead of after global sync.

### Layout

```
vc_status_bot.py        entry point, loads the cogs
cogs/vc_status.py       VC emoji statuses
cogs/features.py        saved server feature switches and slash-command gates
cogs/slowmode.py        selective message cooldowns for individual members
slowmode_guilds.json    servers where selective slowmode is available
cogs/instagram_embed.py Instagram link embeds
cogs/music.py           music commands and resource reporting
cogs/song_search.py     song suggestions for /play and /karaoke
cogs/player.py          voice connections, queue advancement and recovery
cogs/audio.py           shared media lookup and FFmpeg startup
cogs/media_safety.py    public media URL checks and yt-dlp transport
cogs/storage.py         atomic JSON persistence
cogs/music_controls.py  persistent playback buttons and song input forms
cogs/messages.py        reusable public webhook delivery
cogs/lyrics.py          shared lyrics lookup, PCM clock, and webhook display
cogs/karaoke.py         instrumental preparation with lyrics enabled by default
cogs/karaoke_worker.py  isolated Demucs/MDX separation worker
```
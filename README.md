<div align="center">

# Market Pliers

**A Discord bot for shared music queues, karaoke nights and voice channel statuses.**

[Host your own](setup.md) · [Commands](#command-guide) · [GPU karaoke](setup.md#karaoke)

</div>

## From a song request to a singalong

Join voice and type a few letters in `/play`. Pick a recording by title, artist and duration, or paste a song or playlist link. Everyone sees what's playing, who picked it and how many songs are waiting. **Show commands** opens a private guide so the controls don't fill the chat.

> **Now playing** · Example player view  
> **My Way** · Frank Sinatra  
> Requested by Alex · 4:35 · 3 songs queued  
> Lyrics on · Loop off

**Keep the queue moving.** Market Pliers starts preparing the next song up to eight seconds before the current one ends. If a stream drops, it tries to resume the same recording rather than switching to a different version. After a bot restart, join voice and use `/resume` to bring the queue back.

**Take the lead.** Use `/karaoke` to separate the vocals from a track and play the instrumental. Synced lyrics follow playback when available. If only plain lyrics are available, browse them a page at a time. Vocal removal runs locally on CPU or a compatible GPU and can take a few minutes.

## Beyond music

- **Voice channel statuses.** Pick a custom or Unicode emoji with `/vcadd`. The channel status changes as people join and leave. Pause updates for one channel with `/vctoggle`.
- **Instagram previews.** Share a post, reel or share link and the bot posts an OGInstagram preview. Wrap the link in `<...>` to skip it.
- **Per-server settings.** Use `/features` to see what's enabled. Members with **Manage Server** can switch music, karaoke, Instagram previews, voice statuses and the join sound on or off independently.

## Command guide

| I want to… | Commands |
| --- | --- |
| Find a song or queue a playlist | `/play` |
| Sing along or follow the words | `/karaoke` · `/lyrics` |
| See what's playing or move the player here | `/nowplaying` · `/controls` |
| Check or rearrange the queue | `/queue` · `/move` · `/shuffle` |
| Control playback | `/pause` · `/resume` · `/skip` · `/loop` |
| Disconnect and clear the queue | `/leave` |
| Personalize voice statuses | `/vcadd` · `/vcdelete` · `/vclist` · `/vcstatus` · `/vctoggle` |
| Manage this server | `/features` · `/toggle` · `/joinsound` |

## Self-hosting

Rust handles Discord, voice playback and per-server queues. Python workers handle media lookup, lyrics and vocal separation. SQLite saves settings and queue references. Music streams without a local library, though karaoke needs temporary storage. A search result doesn't guarantee the provider will allow playback.

**[Read the setup guide](setup.md)** for Discord permissions, Windows and Linux installation, migration from Python, and optional MDX or Demucs acceleration.

For the bot hosted by ItsMoakey: [Terms of Service](https://bot.itsmoakey.net/terms.html) · [Privacy Policy](https://bot.itsmoakey.net/privacy.html)

use crate::{
    Error,
    serenity::{AutocompleteChoice, GuildId},
};
use sha2::{Digest, Sha256};
use songbird::input::codecs::get_codec_registry;
use std::{
    collections::HashMap,
    fs,
    path::{Path, PathBuf},
};
use symphonia::{
    core::{
        io::MediaSourceStream,
        meta::{Limit, MetadataOptions, StandardTagKey, Value},
        probe::Hint,
    },
    default::get_probe,
};

#[derive(Clone)]
pub struct Song {
    pub id: String,
    pub title: String,
    pub path: PathBuf,
    pub duration: Option<u64>,
}

struct Entry {
    song: Song,
    searchable: String,
}

#[derive(Default)]
pub struct Library {
    guild: Option<GuildId>,
    entries: Vec<Entry>,
    // A duplicate mapping is ambiguous, not a reason to pick the first file.
    videos: HashMap<String, Option<usize>>,
}

fn tagged_stem(stem: &str) -> Option<(&str, &str)> {
    let (name, id) = stem.strip_suffix(']')?.rsplit_once(" [")?;
    (!name.trim().is_empty()
        && id.len() == 11
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_')))
    .then_some((name, id))
}

fn video_id(link: &str) -> Option<String> {
    let url = reqwest::Url::parse(link).ok()?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
    {
        return None;
    }
    match url.host_str()? {
        "youtu.be" => Some(url.path().strip_prefix('/')?.to_owned()),
        "youtube.com" | "www.youtube.com" | "music.youtube.com" | "m.youtube.com" => {
            if url.path() != "/watch" {
                return Some(url.path().strip_prefix("/shorts/")?.to_owned());
            }
            let mut ids = url.query_pairs().filter(|(key, _)| key == "v");
            let (_, id) = ids.next()?;
            ids.next().is_none().then(|| id.into_owned())
        }
        _ => None,
    }
}

impl Library {
    pub async fn load(root: PathBuf, guild: GuildId) -> Result<Self, Error> {
        tokio::task::spawn_blocking(move || Self::scan(root, guild)).await?
    }

    fn scan(root: PathBuf, guild: GuildId) -> Result<Self, Error> {
        let root = std::path::absolute(root)?;
        #[cfg(windows)]
        if !matches!(root.components().next(), Some(std::path::Component::Prefix(p))
            if matches!(p.kind(), std::path::Prefix::Disk(_) | std::path::Prefix::VerbatimDisk(_)))
        {
            return Err("The music library must be on a local drive".into());
        }
        if !unlinked_directory(&root) {
            return Err("The music library must exist and cannot contain links in its path".into());
        }

        let mut entries = Vec::new();
        let mut pending = vec![root.clone()];
        while let Some(dir) = pending.pop() {
            for item in fs::read_dir(dir)? {
                let item = item?;
                let metadata = item.metadata()?;
                if linked(&metadata) {
                    continue;
                }
                if metadata.is_dir() {
                    pending.push(item.path());
                } else if metadata.is_file()
                    && let Some(song) = probe(&root, item.path())
                {
                    entries.push(Entry {
                        searchable: song.title.to_lowercase(),
                        song,
                    });
                }
            }
        }
        entries.sort_unstable_by(|a, b| {
            a.searchable
                .cmp(&b.searchable)
                .then_with(|| a.song.id.cmp(&b.song.id))
        });
        let mut videos = HashMap::new();
        for (index, entry) in entries.iter().enumerate() {
            if let Some(stem) = entry.song.path.file_stem().and_then(|s| s.to_str())
                && let Some((_, id)) = tagged_stem(stem)
            {
                videos
                    .entry(id.to_owned())
                    .and_modify(|slot| *slot = None)
                    .or_insert(Some(index));
            }
        }
        Ok(Self {
            guild: Some(guild),
            entries,
            videos,
        })
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    fn matches<'a>(&'a self, query: &str) -> impl Iterator<Item = &'a Song> {
        let text = (!query.starts_with("local:")).then(|| query.to_lowercase());
        self.entries
            .iter()
            .filter(move |entry| match &text {
                None => entry.song.id == query,
                Some(text) => text
                    .split_whitespace()
                    .all(|word| entry.searchable.contains(word)),
            })
            .map(|entry| &entry.song)
    }

    pub fn search(&self, guild: GuildId, query: &str) -> Vec<AutocompleteChoice> {
        if self.guild != Some(guild) {
            return Vec::new();
        }
        self.matches(query.trim())
            .take(25)
            .map(|song| AutocompleteChoice::new(choice_name(song), song.id.clone()))
            .collect()
    }

    pub fn resolve(&self, guild: GuildId, query: &str) -> Option<&Song> {
        let query = query.trim();
        if self.guild != Some(guild) || query.is_empty() {
            return None;
        }
        let song = if query.contains("://") {
            // A link must never match by title, artist or partial ID.
            if self.videos.is_empty() {
                return None;
            }
            let index = (*self.videos.get(&video_id(query)?)?)?;
            &self.entries[index].song
        } else {
            let mut matches = self.matches(query);
            let song = matches.next()?;
            if matches.next().is_some() {
                return None;
            }
            song
        };
        // A queued ID must not silently select a different track or a new symlink.
        (unlinked_directory(song.path.parent()?)
            && fs::symlink_metadata(&song.path).is_ok_and(|meta| meta.is_file() && !linked(&meta)))
        .then_some(song)
    }
}

fn linked(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        // Junctions can escape the library just like symbolic links.
        metadata.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    metadata.is_symlink()
}

fn unlinked_directory(path: &Path) -> bool {
    path.ancestors()
        .take_while(|p| p.has_root())
        .all(|p| fs::symlink_metadata(p).is_ok_and(|meta| meta.is_dir() && !linked(&meta)))
}

fn probe(root: &Path, path: PathBuf) -> Option<Song> {
    let extension = path.extension()?.to_str()?.to_ascii_lowercase();
    match extension.as_str() {
        "aac" | "aif" | "aiff" | "aifc" | "caf" | "flac" | "m4a" | "mka" | "mp1" | "mp2"
        | "mp3" | "oga" | "ogg" | "opus" | "wav" | "wave" => (),
        _ => return None,
    }
    let stream = MediaSourceStream::new(Box::new(fs::File::open(&path).ok()?), Default::default());
    let options = MetadataOptions {
        limit_visual_bytes: Limit::Maximum(0),
        ..Default::default()
    };
    let mut media = get_probe()
        .format(
            Hint::new().with_extension(&extension),
            stream,
            &Default::default(),
            &options,
        )
        .ok()?;
    let codec = &media
        .format
        .tracks()
        .iter()
        .find(|track| {
            get_codec_registry()
                .get_codec(track.codec_params.codec)
                .is_some()
        })?
        .codec_params;
    let duration = codec.n_frames.and_then(|frames| {
        let seconds = if let Some(base) = codec.time_base {
            base.calc_time(frames).seconds
        } else {
            frames.checked_div(u64::from(codec.sample_rate?))?
        };
        Some(seconds.max(1))
    });

    // ID3 can precede the container. Other formats store tags inside it.
    let tags = [media.metadata.get(), Some(media.format.metadata())];
    let tag = |key| {
        tags.iter()
            .flatten()
            .filter_map(|metadata| metadata.current())
            .flat_map(|revision| revision.tags())
            .find_map(|tag| match &tag.value {
                Value::String(value) if tag.std_key == Some(key) && !value.trim().is_empty() => {
                    Some(value.as_str())
                }
                _ => None,
            })
    };
    let stem = path.file_stem()?.to_string_lossy();
    let name = tagged_stem(&stem).map_or(stem.as_ref(), |(name, _)| name);
    let mut title = clean(tag(StandardTagKey::TrackTitle).unwrap_or(name));
    if title.is_empty() {
        return None;
    }
    if let Some(artist) = tag(StandardTagKey::Artist).or_else(|| tag(StandardTagKey::AlbumArtist)) {
        title.push_str(" - ");
        title.push_str(&clean(artist));
    }
    // Hash relative names, not discovery order or mutable display tags.
    let relative = path.strip_prefix(root).ok()?;
    let id = format!(
        "local:{:x}",
        Sha256::digest(relative.as_os_str().as_encoded_bytes())
    );
    Some(Song {
        id,
        title,
        path,
        duration,
    })
}

fn clean(value: &str) -> String {
    value
        .trim()
        .chars()
        .take(512)
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect()
}

fn choice_name(song: &Song) -> String {
    let suffix = match song.duration {
        Some(seconds) => format!(" [{:02}:{:02}]", seconds / 60, seconds % 60),
        None => " [--:--]".to_owned(),
    };
    let room = 100 - suffix.len();
    if let Some((title, artist)) = song.title.rsplit_once(" - ") {
        let room = room - 3;
        let artist_room = (room / 2).max(room.saturating_sub(title.encode_utf16().count()));
        let artist = shorten(artist, artist_room);
        let title = shorten(title, room - artist.encode_utf16().count());
        format!("{title} - {artist}{suffix}")
    } else {
        format!("{}{suffix}", shorten(&song.title, room))
    }
}

fn shorten(text: &str, limit: usize) -> &str {
    let mut used = 0;
    for (offset, ch) in text.char_indices() {
        used += ch.len_utf16();
        if used > limit {
            return text[..offset].trim_end();
        }
    }
    text
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duplicate_titles_require_stable_ids() -> Result<(), Error> {
        let dir = tempfile::tempdir()?;
        let root = dir.path();
        fs::create_dir(root.join("album"))?;
        // One second of 8 kHz mono PCM.
        let mut wav = b"RIFFd\x1f\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x40\x1f\0\0\x40\x1f\0\0\x01\0\x08\0data\x40\x1f\0\0".to_vec();
        wav.extend([128; 8000]);
        fs::write(root.join("album/Track.WAV"), &wav)?;
        fs::write(root.join("invalid.mp3"), b"not audio")?;
        fs::write(root.join("other.txt"), &wav)?;
        #[cfg(unix)]
        std::os::unix::fs::symlink(root, root.join("album/loop"))?;
        let guild = GuildId::new(1);
        let first = Library::scan(root.to_owned(), guild)?;
        assert_eq!(first.len(), 1);
        let selected = first.resolve(guild, " tRaCk ").unwrap();
        assert_eq!(selected.duration, Some(1));
        assert!(first.resolve(guild, "album/Track.WAV").is_none());
        assert!(first.resolve(guild, "").is_none());

        fs::write(root.join("Track.wav"), &wav)?;
        let second = Library::scan(root.to_owned(), guild)?;
        assert!(second.resolve(guild, "Track").is_none());
        assert_eq!(
            second.resolve(guild, &selected.id).unwrap().path,
            selected.path
        );
        fs::remove_file(&selected.path)?;
        assert!(second.resolve(guild, &selected.id).is_none());
        Ok(())
    }

    #[test]
    fn long_choices_keep_artist_and_time() {
        let song = Song {
            title: format!("{} - Artist", "𝄞".repeat(100)),
            duration: Some(249),
            path: PathBuf::new(),
            id: String::new(),
        };
        let label = choice_name(&song);
        assert!(label.encode_utf16().count() <= 100);
        assert!(label.ends_with(" - Artist [04:09]"));
    }
}

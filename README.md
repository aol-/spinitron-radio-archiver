# Spinitron Radio Archiver (`spinitron-radio-archiver`)

Config-driven radio broadcast capture, on-demand archive fetcher, Icecast reconnect segment-concatenation engine, Spinitron playlist track splitter, `.cue` cuesheet + UTF-8 `.m3u8` playlist & JSON metadata exporter, archive integrity verifier, and ID3v2.3 album-art tagger.

## Features

- **Resilient live capture with segment concatenation (`record_show.sh`)**: Pulls published StreamGuys / HTML `data-stream` archives or captures live (`--live`) with FFmpeg HTTP reconnect flags *plus* multi-segment outer recovery loops (`--max-reconnects`, `--reconnect-delay`). When Icecast/StreamGuys drops a connection mid-broadcast, valid segments are preserved, corrupt 0s stubs are discarded, and valid segments are losslessly concatenated (`ffmpeg -f concat -c copy`) instead of truncating or losing the show.
- **Dry-run & CLI ergonomics (`record_show.sh`)**: Supports `--help`, `--version`, `--config`, `--live`, `--date`, `--dry-run [--json]`, `--max-reconnects`, `--reconnect-delay`, `--no-cue`, and `--no-m3u8`, with strict date, timeout, and config validation.
- **Clean Spinitron track splitting (`split_broadcast.py`)**: Aligns track boundaries against Spinitron timestamps (chronologically sorted, clamped against pre-show/post-EOF boundary spins, malformed spins warned & skipped), keeping DJ voiceovers at the *end* of the preceding track so each numbered MP3 starts cleanly on the song intro.
- **Atomic `.cue`, UTF-8 `.m3u8` & JSON metadata export**: Atomically writes a Red Book `MM:SS:FF` `.cue` cuesheet, an extended UTF-8 `#EXTM3U` / `#EXTINF` `.m3u8` playlist, and `metadata.json` alongside split MP3s (or standalone via `--cue-only` / `--spins-file` / `--dry-run --json`).
- **Archive integrity verifier (`split_broadcast.py --verify <album_dir> [--json]`)**: Read-only check validating `metadata.json` schema, contiguous `01..NN` track sequence & monotonic timestamps, non-empty audio frames via `ffprobe` packet count on every track MP3, `.cue` / `.m3u8` / `metadata.json` parity, and total duration consistency.
- **Zero re-encoding on split**: Cuts segments losslessly (`-c copy`) into atomic temp files, embeds clean ID3v2.3 tags & JPEG/PNG cover art via `mutagen` (lazy-imported only during tagging), and optionally triggers a Plex library scan (`PLEX_HOST` + `PLEX_SECTION_ID` + optional `PLEX_TOKEN`).

## Quick Start

```bash
pip install mutagen
install -Dm755 record_show.sh split_broadcast.py ~/.local/bin/
mkdir -p ~/.config/radio-archiver
cp examples/wyxr.conf.example ~/.config/radio-archiver/wyxr.conf
~/.local/bin/record_show.sh ~/.config/radio-archiver/wyxr.conf --dry-run
~/.local/bin/record_show.sh ~/.config/radio-archiver/wyxr.conf
```

### Export `.cue` / `.m3u8` & Verify Split Archives

```bash
# Export .cue, .m3u8 & metadata.json offline without re-splitting MP3s
python3 split_broadcast.py \
  --input "/path/to/Show - 2026-05-01.mp3" \
  --date 2026-05-01 \
  --spins-file /path/to/spins.json \
  --output-dir ./out \
  --cue-only

# Verify integrity of a split broadcast directory (read-only)
python3 split_broadcast.py --verify "/path/to/Show/2026-05-01" --json
```

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

GPL-3.0-or-later — [labs.yuup.com](https://labs.yuup.com)

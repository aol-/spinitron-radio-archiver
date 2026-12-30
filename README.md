# Spinitron Radio Archiver (`spinitron-radio-archiver`)

Config-driven radio broadcast capture, on-demand archive fetcher, Icecast reconnect segment-concatenation engine, Spinitron playlist track splitter, `.cue` cuesheet & JSON metadata exporter, and ID3v2.3 album-art tagger.

## Features

- **Resilient live capture with segment concatenation (`record_show.sh`)**: Pulls published StreamGuys / HTML `data-stream` archives or captures live (`--live`) with FFmpeg HTTP reconnect flags *plus* multi-segment outer recovery loops (`--max-reconnects`, `--reconnect-delay`). When Icecast/StreamGuys drops a connection mid-broadcast, valid segments are preserved and losslessly concatenated (`ffmpeg -f concat -c copy`) instead of truncating or losing the show.
- **Dry-run & CLI ergonomics (`record_show.sh`)**: Supports `--help`, `--version`, `--config`, `--live`, `--date`, `--dry-run [--json]`, `--max-reconnects`, `--reconnect-delay`, and `--no-cue`, with strict date and config validation.
- **Clean Spinitron track splitting (`split_broadcast.py`)**: Aligns track boundaries against Spinitron timestamps (chronologically sorted, clamped against pre-show/post-EOF boundary spins), keeping DJ voiceovers at the *end* of the preceding track so each numbered MP3 starts cleanly on the song intro.
- **`.cue` cuesheet & structured JSON metadata export**: Automatically writes a Red Book `MM:SS:FF` `.cue` cuesheet and `metadata.json` tracklist alongside split MP3s (or standalone via `--cue-only` / `--spins-file` / `--dry-run --json`).
- **Zero re-encoding on split**: Cuts segments losslessly (`-c copy`), embeds clean ID3v2.3 tags & JPEG/PNG cover art via `mutagen`, and optionally triggers a Plex library scan (`PLEX_HOST` + `PLEX_SECTION_ID` + optional `PLEX_TOKEN`).

## Quick Start

```bash
pip install mutagen
install -Dm755 record_show.sh split_broadcast.py ~/.local/bin/
mkdir -p ~/.config/radio-archiver
cp examples/wyxr.conf.example ~/.config/radio-archiver/wyxr.conf
~/.local/bin/record_show.sh ~/.config/radio-archiver/wyxr.conf --dry-run
~/.local/bin/record_show.sh ~/.config/radio-archiver/wyxr.conf
```

### Export `.cue` & Metadata Offline

```bash
python3 split_broadcast.py \
  --input "/path/to/Show - 2026-05-01.mp3" \
  --date 2026-05-01 \
  --spins-file /path/to/spins.json \
  --output-dir ./out \
  --cue-only
```

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## License

GPL-3.0-or-later — [labs.yuup.com](https://labs.yuup.com)

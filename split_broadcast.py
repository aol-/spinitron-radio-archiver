#!/usr/bin/env python3
"""
Spinitron Broadcast Splitter, Cuesheet Generator & ID3v2 Tagger.
Splits long continuous radio archive MP3s into individual tracks using Spinitron
timestamp logs, keeping DJ commentary at the *end* of the preceding track so every
track begins cleanly on the music start, and exports .cue cuesheets + JSON metadata.
"""

import argparse
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Optional

VERSION = "1.4.0"


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def sanitize(name: str, max_len: int = 100) -> str:
    cleaned = re.sub(r'[/\\?%*:|"<>]', "-", str(name))
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" -.")
    return cleaned or "Untitled"


def parse_iso_timestamp(ts: str) -> datetime:
    text = str(ts).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        dt = datetime.strptime(text, "%Y-%m-%dT%H:%M:%S%z")
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone offset: {ts!r}")
    return dt


def get_file_duration(file_path: Path) -> float:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(file_path),
        ],
        capture_output=True, text=True, check=True,
    )
    dur = float(res.stdout.strip())
    if not math.isfinite(dur) or dur <= 0:
        raise ValueError(f"Invalid audio duration reported by ffprobe: {dur}")
    return dur


def parse_spins_payload(raw_text: str) -> list[dict]:
    """Parse Spinitron spin items from HTML <code> blocks or raw JSON and sort chronologically."""
    blocks = re.findall(r"<code>\s*(\{.*?\})\s*</code>", raw_text, re.DOTALL)
    items: Optional[list] = None

    if blocks:
        # Legacy Spinitron PHP pages often embed 2 <code> blocks where block[1] holds spins.
        candidates = ([blocks[1]] if len(blocks) >= 2 else []) + blocks
        for block in candidates:
            for candidate_str in (block, html.unescape(block)):
                try:
                    parsed = json.loads(candidate_str)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
                    items = parsed["items"]
                    break
            if items is not None:
                break

    if items is None:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
            items = parsed["items"]
        elif isinstance(parsed, list):
            items = parsed
        else:
            return []

    valid_items: list[tuple[float, dict]] = []
    for s in items:
        if not isinstance(s, dict) or not s.get("start"):
            continue
        try:
            ts = parse_iso_timestamp(s["start"]).timestamp()
        except ValueError as exc:
            print(f"[!] Skipping spin with invalid timestamp ({exc}): {s.get('artist', '')} - {s.get('song', '')}", file=sys.stderr)
            continue
        valid_items.append((ts, s))
    # Sort chronologically by timestamp while preserving relative order for equal timestamps
    valid_items.sort(key=lambda pair: pair[0])
    return [s for _, s in valid_items]


def fetch_spins(url: str) -> list[dict]:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw_text = resp.read().decode("utf-8", errors="ignore")
    return parse_spins_payload(raw_text)


def load_spins(url: str = "", spins_file: str = "") -> list[dict]:
    if spins_file:
        path = Path(spins_file).resolve()
        if not path.exists():
            raise FileNotFoundError(f"Spins file not found: {path}")
        return parse_spins_payload(path.read_text(encoding="utf-8", errors="ignore"))
    return fetch_spins(url)


def align_tracks(
    spins: list[dict],
    broadcast_start: datetime,
    file_duration: float,
    host_artist: str = "Show Host",
    intro_threshold: float = 15.0,
    merge_threshold: float = 3.0,
) -> list[dict]:
    """Align Spinitron spins to audio offsets with intro detection, clamping, and merge dedup."""
    if file_duration <= 0 or not math.isfinite(file_duration):
        raise ValueError(f"file_duration must be positive, got {file_duration}")

    track_entries: list[dict] = []
    for s in spins:
        try:
            s_start = parse_iso_timestamp(s["start"])
        except (KeyError, TypeError, ValueError) as exc:
            print(
                f"[!] Skipping spin with malformed start timestamp ({exc}): "
                f"{s.get('artist', '')} - {s.get('song', '')}",
                file=sys.stderr,
            )
            continue
        raw_offset = (s_start - broadcast_start).total_seconds()
        if raw_offset >= file_duration - 0.5:
            print(
                f"[!] Skipping spin past broadcast end ({raw_offset:.1f}s >= {file_duration:.1f}s): "
                f"{s.get('artist', '')} - {s.get('song', '')}",
                file=sys.stderr,
            )
            continue

        clamped_start = max(0.0, raw_offset)
        artist = (s.get("artist") or "").strip() or "Various Artists"
        song = (s.get("song") or "").strip() or "Untitled Track"
        release = (s.get("release") or "").strip()
        label = (s.get("label") or "").strip()

        if track_entries and abs(clamped_start - track_entries[-1]["start"]) < merge_threshold:
            if artist not in track_entries[-1]["artist"].split(" / "):
                track_entries[-1]["artist"] += f" / {artist}"
            if song not in track_entries[-1]["song"].split(" / "):
                track_entries[-1]["song"] += f" / {song}"
            if release and not track_entries[-1]["release"]:
                track_entries[-1]["release"] = release
            if label and not track_entries[-1]["label"]:
                track_entries[-1]["label"] = label
            continue

        track_entries.append(
            {
                "start": clamped_start,
                "artist": artist,
                "song": song,
                "release": release,
                "label": label,
            }
        )

    final_tracks: list[dict] = []
    if track_entries and track_entries[0]["start"] > intro_threshold:
        final_tracks.append(
            {
                "start": 0.0,
                "end": track_entries[0]["start"],
                "artist": host_artist,
                "song": "Show Opening & DJ Intro",
                "release": "",
                "label": "",
            }
        )

    for i, entry in enumerate(track_entries):
        start = entry["start"]
        end = track_entries[i + 1]["start"] if (i + 1 < len(track_entries)) else file_duration
        end = min(file_duration, end)
        if end <= start:
            continue
        final_tracks.append(
            {
                "start": start,
                "end": end,
                "artist": entry["artist"],
                "song": entry["song"],
                "release": entry["release"],
                "label": entry["label"],
            }
        )

    return final_tracks


def format_cue_timestamp(seconds: float) -> str:
    """Format seconds as Red Book CUE MM:SS:FF (75 frames/sec), half-up rounded with safe carry."""
    clamped = max(0.0, float(seconds))
    total_frames = int(math.floor(clamped * 75.0 + 0.5))
    frames = total_frames % 75
    total_secs = total_frames // 75
    secs = total_secs % 60
    mins = total_secs // 60
    return f"{mins:02d}:{secs:02d}:{frames:02d}"


def escape_cue_string(value: str) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(value)).strip()
    return cleaned.replace('"', "'")


def generate_cuesheet(
    tracks: list[dict],
    audio_filename: str,
    show_name: str,
    album_name: str,
    date: str,
    station: str,
    dj: str,
    genre: str = "Radio",
) -> str:
    """Generate a standard .cue cuesheet referencing the full broadcast MP3."""
    year = date[:4]
    lines = [
        f'REM GENRE "{escape_cue_string(genre)}"',
        f"REM DATE {year}",
        f'REM COMMENT "Recorded from {escape_cue_string(station)} - {escape_cue_string(show_name)} ({escape_cue_string(dj)}, {date})"',
        f'PERFORMER "{escape_cue_string(show_name)}"',
        f'TITLE "{escape_cue_string(album_name)}"',
        f'FILE "{escape_cue_string(audio_filename)}" MP3',
    ]
    for idx, t in enumerate(tracks, 1):
        lines.append(f"  TRACK {idx:02d} AUDIO")
        lines.append(f'    TITLE "{escape_cue_string(t["song"])}"')
        lines.append(f'    PERFORMER "{escape_cue_string(t["artist"])}"')
        if t.get("release"):
            lines.append(f'    REM ALBUM "{escape_cue_string(t["release"])}"')
        if t.get("label"):
            lines.append(f'    REM LABEL "{escape_cue_string(t["label"])}"')
        lines.append(f"    INDEX 01 {format_cue_timestamp(t['start'])}")
    return "\n".join(lines) + "\n"


def track_filename(index: int, artist: str, song: str) -> str:
    return f"{index:02d} - {sanitize(artist, 80)} - {sanitize(song, 100)}.mp3"


def build_metadata_export(
    tracks: list[dict],
    audio_file: str,
    show_name: str,
    album_name: str,
    date: str,
    station: str,
    dj: str,
    genre: str,
    file_duration: float,
    cue_file: Optional[str] = None,
) -> dict:
    """Build structured JSON metadata for the broadcast and aligned tracks."""
    exported_tracks = []
    for idx, t in enumerate(tracks, 1):
        entry = {
            "track_number": idx,
            "artist": t["artist"],
            "song": t["song"],
            "start_seconds": round(t["start"], 3),
            "end_seconds": round(t["end"], 3),
            "duration_seconds": round(t["end"] - t["start"], 3),
            "cue_index": format_cue_timestamp(t["start"]),
            "filename": track_filename(idx, t["artist"], t["song"]),
        }
        if t.get("release"):
            entry["release"] = t["release"]
        if t.get("label"):
            entry["label"] = t["label"]
        exported_tracks.append(entry)

    return {
        "schema_version": 1,
        "generator": f"spinitron-radio-archiver v{VERSION}",
        "show_name": show_name,
        "album": album_name,
        "date": date,
        "station": station,
        "dj": dj,
        "genre": genre,
        "source_file": audio_file,
        "duration_seconds": round(file_duration, 3),
        "cue_file": cue_file,
        "track_count": len(exported_tracks),
        "tracks": exported_tracks,
    }


def tag_file(
    file_path: Path,
    title: str,
    artist: str,
    album_artist: str,
    album: str,
    track_str: str,
    year: str,
    date: str,
    station: str,
    dj: str,
    cover_art: Optional[Path] = None,
    genre: str = "Radio",
) -> None:
    from mutagen.id3 import APIC, COMM, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPUB, TRCK

    try:
        audio = ID3(str(file_path))
    except Exception:
        audio = ID3()

    audio.delall("COMM")
    audio.delall("APIC")

    audio.add(TIT2(encoding=3, text=title))
    audio.add(TPE1(encoding=3, text=artist))
    audio.add(TPE2(encoding=3, text=album_artist))
    audio.add(TALB(encoding=3, text=album))
    audio.add(TRCK(encoding=3, text=track_str))
    audio.add(TDRC(encoding=3, text=year))
    audio.add(TCON(encoding=3, text=genre))
    audio.add(TPUB(encoding=3, text=station))
    audio.add(
        COMM(
            encoding=3,
            lang="eng",
            desc="",
            text=f"Recorded from {station} - {album_artist} ({dj}, {date}).",
        )
    )

    if cover_art and cover_art.exists():
        img_data = cover_art.read_bytes()
        mime = "image/png" if img_data.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
        audio.add(APIC(encoding=3, mime=mime, type=3, desc="Album cover", data=img_data))
    audio.save(str(file_path), v2_version=3)


def split_broadcast(args: argparse.Namespace) -> int:
    # Validate date and start timestamp up front
    try:
        datetime.strptime(args.date, "%Y-%m-%d")
        b_start = parse_iso_timestamp(f"{args.date}T{args.start_time}{args.tz_offset}")
    except ValueError as exc:
        print(f"Error: Invalid date/start-time/tz-offset: {exc}", file=sys.stderr)
        return 2

    full_file = Path(args.input).resolve()
    if not args.dry_run and not args.cue_only and not full_file.exists():
        raise FileNotFoundError(f"Input audio not found: {full_file}")
    if args.duration is None and not full_file.exists():
        raise FileNotFoundError(f"Input audio not found (or pass --duration): {full_file}")

    if args.spins_file:
        feed_desc = args.spins_file
        spins = load_spins(spins_file=args.spins_file)
    else:
        if args.spinitron_url:
            feed_url = args.spinitron_url
        else:
            feed_url = args.spinitron_url_template.format(date=args.date, show_id=args.show_id)
        feed_desc = feed_url
        spins = load_spins(url=feed_url)

    if not spins:
        print(f"[!] No Spinitron spins found at: {feed_desc}", file=sys.stderr)
        return 1

    file_dur = float(args.duration) if args.duration is not None else get_file_duration(full_file)
    final_tracks = align_tracks(
        spins=spins,
        broadcast_start=b_start,
        file_duration=file_dur,
        host_artist=args.artist,
    )
    if not final_tracks:
        print("[!] No aligned tracks fell within broadcast audio duration.", file=sys.stderr)
        return 1

    album_dir = Path(args.output_dir).resolve()
    year = args.date[:4]
    album_name = f"{args.show_name} ({args.date})"
    cue_path: Optional[Path] = None
    if not args.no_cue:
        cue_path = (
            Path(args.cue_out).resolve()
            if args.cue_out
            else (album_dir / f"{sanitize(args.show_name, 80)} - {args.date}.cue")
        )
    meta_path: Optional[Path] = None
    if not args.no_metadata:
        meta_path = (
            Path(args.metadata_out).resolve()
            if args.metadata_out
            else (album_dir / "metadata.json")
        )

    metadata = build_metadata_export(
        tracks=final_tracks,
        audio_file=full_file.name,
        show_name=args.show_name,
        album_name=album_name,
        date=args.date,
        station=args.station,
        dj=args.artist,
        genre=args.genre,
        file_duration=file_dur,
        cue_file=cue_path.name if cue_path else None,
    )

    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "output_dir": str(album_dir),
                        "cue_path": str(cue_path) if cue_path else None,
                        "metadata_path": str(meta_path) if meta_path else None,
                        "metadata": metadata,
                    },
                    indent=2,
                )
            )
        else:
            print(f"[DRY-RUN] {album_name} ({len(final_tracks)} tracks, {file_dur:.1f}s)")
            for item in metadata["tracks"]:
                print(
                    f"  [{item['track_number']:02d}] {item['cue_index']} "
                    f"({item['start_seconds']:.1f}s->{item['end_seconds']:.1f}s) "
                    f"{item['artist']} - {item['song']}"
                )
        return 0

    album_dir.mkdir(parents=True, exist_ok=True)
    cover_art = Path(args.cover).resolve() if args.cover else (full_file.parent.parent / "cover.jpg").resolve()
    if cover_art.exists():
        for cover_name in ("cover.jpg", "folder.jpg"):
            dest_cover = (album_dir / cover_name).resolve()
            if cover_art != dest_cover:
                shutil.copy2(cover_art, dest_cover)

    if cue_path is not None:
        cue_content = generate_cuesheet(
            tracks=final_tracks,
            audio_filename=full_file.name,
            show_name=args.show_name,
            album_name=album_name,
            date=args.date,
            station=args.station,
            dj=args.artist,
            genre=args.genre,
        )
        atomic_write_text(cue_path, cue_content)
        print(f"Wrote cuesheet: {cue_path}")

    if meta_path is not None:
        atomic_write_text(meta_path, json.dumps(metadata, indent=2) + "\n")
        print(f"Wrote metadata: {meta_path}")

    if not args.cue_only:
        total = len(final_tracks)
        for idx, t in enumerate(final_tracks, 1):
            fname = track_filename(idx, t["artist"], t["song"])
            out_path = album_dir / fname
            print(f"[{idx:02d}/{total:02d}] {t['start']:.1f}s -> {t['end']:.1f}s : {t['artist']} - {t['song']}")
            if not out_path.exists() or out_path.stat().st_size < 5000:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-nostdin",
                        "-ss", str(t["start"]), "-to", str(t["end"]),
                        "-i", str(full_file), "-c", "copy", str(out_path),
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            tag_file(
                out_path,
                t["song"],
                t["artist"],
                args.show_name,
                album_name,
                f"{idx}/{total}",
                year,
                args.date,
                args.station,
                args.artist,
                cover_art,
                genre=args.genre,
            )

        if args.plex_host and args.plex_section:
            try:
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://{args.plex_host}:32400/library/sections/{args.plex_section}/refresh"
                    ),
                    timeout=5,
                )
            except Exception as e:
                print(f"Plex refresh notice: {e}")

        print(f"Split {total} track(s) into {album_dir}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Split radio archive MP3s into tagged tracks & export CUE/JSON metadata via Spinitron timestamps."
    )
    parser.add_argument("--version", "-V", action="version", version=f"spinitron-radio-archiver v{VERSION}")
    parser.add_argument("--input", "-i", required=True, help="Path to full broadcast MP3")
    parser.add_argument("--date", "-d", required=True, help="Broadcast date (YYYY-MM-DD)")
    parser.add_argument("--output-dir", "-o", required=True, help="Directory to write numbered track MP3s & exports")
    parser.add_argument("--start-time", default="10:00:15", help="Broadcast air start time HH:MM:SS (default: 10:00:15)")
    parser.add_argument("--tz-offset", default="-0500", help="Timezone UTC offset of start-time (default: -0500)")
    parser.add_argument("--show-id", default="", help="Spinitron show ID")
    parser.add_argument("--spinitron-url", default="", help="Direct Spinitron playlist URL (overrides template)")
    parser.add_argument("--spins-file", default="", help="Local Spinitron JSON or HTML file (offline mode)")
    parser.add_argument(
        "--spinitron-url-template",
        default="https://files.wyxr.org/static-html/api-spinitron/playlists.php?date={date}&show_id={show_id}",
        help="Spinitron endpoint template containing {date} and {show_id}",
    )
    parser.add_argument("--show-name", default="Radio Show")
    parser.add_argument("--artist", default="Show Host")
    parser.add_argument("--station", default="Community Radio")
    parser.add_argument("--genre", default="Radio")
    parser.add_argument("--cover", default="", help="Path to front cover JPEG/PNG")
    parser.add_argument("--cue-out", default="", help="Explicit output path for .cue cuesheet")
    parser.add_argument("--no-cue", action="store_true", help="Disable .cue cuesheet export")
    parser.add_argument("--metadata-out", default="", help="Explicit output path for JSON metadata export")
    parser.add_argument("--no-metadata", action="store_true", help="Disable JSON metadata export")
    parser.add_argument("--cue-only", action="store_true", help="Write .cue & metadata.json without splitting MP3s")
    parser.add_argument("--duration", type=float, default=None, help="Explicit broadcast duration in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Compute alignment without writing files or running ffmpeg")
    parser.add_argument("--json", action="store_true", help="Emit --dry-run output as JSON")
    parser.add_argument("--plex-host", default="", help="Optional Plex server host/IP to refresh")
    parser.add_argument("--plex-section", default="", help="Optional Plex library section ID")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return split_broadcast(args)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

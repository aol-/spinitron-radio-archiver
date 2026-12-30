#!/usr/bin/env python3
"""
Spinitron Broadcast Splitter, Cuesheet/M3U8 Exporter, Archive Verifier & ID3v2 Tagger.
Splits long continuous radio archive MP3s into individual tracks using Spinitron
timestamp logs, keeping DJ commentary at the *end* of the preceding track so every
track begins cleanly on the music start, exports .cue cuesheets, UTF-8 .m3u8 playlists,
and structured JSON metadata, and verifies split album archive integrity.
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
from typing import Any, Optional

VERSION = "1.5.0"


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


def _clean_single_line(value: str) -> str:
    return re.sub(r"[\r\n\t]+", " ", str(value)).strip()


def _is_safe_child_filename(album_dir: Path, name: Any) -> bool:
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        return False
    try:
        base = album_dir.resolve()
        candidate = (base / name).resolve()
        return candidate.parent == base
    except OSError:
        return False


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


def probe_audio_integrity(file_path: Path) -> dict[str, Any]:
    """Probe an audio file via ffprobe to verify non-empty audio frames and positive finite duration."""
    if not file_path.is_file():
        return {"ok": False, "exists": False, "size_bytes": 0, "packets": 0, "duration_seconds": 0.0, "error": "file missing"}
    size_bytes = file_path.stat().st_size
    if size_bytes <= 0:
        return {"ok": False, "exists": True, "size_bytes": 0, "packets": 0, "duration_seconds": 0.0, "error": "empty 0-byte file"}

    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "a:0",
                "-count_packets",
                "-show_entries", "stream=codec_name,channels,sample_rate,nb_read_packets:format=duration,size",
                "-of", "json",
                str(file_path),
            ],
            capture_output=True, text=True, check=False,
        )
    except OSError as exc:
        return {"ok": False, "exists": True, "size_bytes": size_bytes, "packets": 0, "duration_seconds": 0.0, "error": f"ffprobe failed to launch: {exc}"}

    if res.returncode != 0:
        err_msg = (res.stderr or "").strip() or f"ffprobe exited with {res.returncode}"
        return {"ok": False, "exists": True, "size_bytes": size_bytes, "packets": 0, "duration_seconds": 0.0, "error": err_msg}

    try:
        payload = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        return {"ok": False, "exists": True, "size_bytes": size_bytes, "packets": 0, "duration_seconds": 0.0, "error": f"invalid ffprobe JSON: {exc}"}

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    if not streams or not isinstance(streams[0], dict):
        return {"ok": False, "exists": True, "size_bytes": size_bytes, "packets": 0, "duration_seconds": 0.0, "error": "no audio stream detected"}

    stream = streams[0]
    codec = str(stream.get("codec_name") or "")
    try:
        packets = int(stream.get("nb_read_packets") or 0)
    except (TypeError, ValueError):
        packets = 0
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    if not codec:
        return {"ok": False, "exists": True, "size_bytes": size_bytes, "packets": packets, "duration_seconds": 0.0, "error": "missing audio codec"}
    if packets <= 0:
        return {"ok": False, "exists": True, "size_bytes": size_bytes, "packets": packets, "duration_seconds": 0.0, "error": "0 decoded audio packets/frames"}
    if not math.isfinite(duration) or duration <= 0.0:
        return {"ok": False, "exists": True, "size_bytes": size_bytes, "packets": packets, "duration_seconds": 0.0, "error": f"non-positive audio duration ({duration})"}

    return {
        "ok": True,
        "exists": True,
        "size_bytes": size_bytes,
        "codec": codec,
        "packets": packets,
        "duration_seconds": round(duration, 3),
        "error": None,
    }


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
    cleaned = _clean_single_line(value)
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


def generate_m3u8(
    tracks: list[dict],
    show_name: str,
    album_name: str,
    date: str,
    station: str,
    dj: str,
) -> str:
    """Generate an extended UTF-8 M3U8 playlist (#EXTM3U / #EXTINF) referencing split track MP3s."""
    lines = [
        "#EXTM3U",
        "#EXTENC:UTF-8",
        f"#PLAYLIST:{_clean_single_line(album_name)}",
        f"#EXT-X-COMMENT:Recorded from {_clean_single_line(station)} - {_clean_single_line(show_name)} ({_clean_single_line(dj)}, {date})",
    ]
    for idx, t in enumerate(tracks, 1):
        dur_int = max(0, int(math.floor(max(0.0, float(t["end"]) - float(t["start"])) + 0.5)))
        display_artist = _clean_single_line(t["artist"])
        display_song = _clean_single_line(t["song"])
        fname = t.get("filename") or track_filename(idx, t["artist"], t["song"])
        lines.append(f"#EXTINF:{dur_int},{display_artist} - {display_song}")
        lines.append(fname)
    return "\n".join(lines) + "\n"


def parse_cuesheet(text: str) -> dict[str, Any]:
    """Parse key structure (FILE + TRACK/TITLE/PERFORMER/INDEX 01) from a .cue cuesheet."""
    audio_file: Optional[str] = None
    tracks: list[dict[str, Any]] = []
    cur: Optional[dict[str, Any]] = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_file = re.match(r'^FILE\s+"([^"]*)"\s+\S+', line, re.IGNORECASE)
        if m_file:
            audio_file = m_file.group(1)
            continue
        m_trk = re.match(r"^TRACK\s+(\d+)\s+AUDIO$", line, re.IGNORECASE)
        if m_trk:
            cur = {"track_number": int(m_trk.group(1)), "title": "", "performer": "", "index_01": ""}
            tracks.append(cur)
            continue
        if cur is not None:
            m_title = re.match(r'^TITLE\s+"([^"]*)"$', line, re.IGNORECASE)
            if m_title:
                cur["title"] = m_title.group(1)
                continue
            m_perf = re.match(r'^PERFORMER\s+"([^"]*)"$', line, re.IGNORECASE)
            if m_perf:
                cur["performer"] = m_perf.group(1)
                continue
            m_idx = re.match(r"^INDEX\s+01\s+(\d+:\d{2}:\d{2})$", line, re.IGNORECASE)
            if m_idx:
                cur["index_01"] = m_idx.group(1)
                continue

    return {"audio_file": audio_file, "tracks": tracks}


def parse_m3u8(text: str) -> dict[str, Any]:
    """Parse an extended UTF-8 .m3u8 playlist (#EXTM3U / #EXTINF + entry filenames)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = [ln.rstrip("\r") for ln in text.splitlines()]
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    has_header = bool(non_empty) and non_empty[0] == "#EXTM3U"

    entries: list[dict[str, Any]] = []
    pending_extinf: Optional[tuple[int, str]] = None
    malformed_extinf: list[str] = []

    for ln in non_empty[1:] if has_header else non_empty:
        if ln.startswith("#EXTINF:"):
            if pending_extinf is not None:
                malformed_extinf.append(f"consecutive #EXTINF without track entry before: {ln}")
            m = re.match(r"^#EXTINF:(-?\d+(?:\.\d+)?)\s*,(.*)$", ln)
            if not m:
                malformed_extinf.append(ln)
                pending_extinf = None
            else:
                dur_val = float(m.group(1))
                pending_extinf = (int(math.floor(dur_val + 0.5)), m.group(2).strip())
        elif ln.startswith("#"):
            continue
        else:
            entries.append(
                {
                    "filename": ln,
                    "has_extinf": pending_extinf is not None,
                    "duration_seconds": pending_extinf[0] if pending_extinf is not None else None,
                    "label": pending_extinf[1] if pending_extinf is not None else "",
                }
            )
            pending_extinf = None

    return {
        "has_header": has_header,
        "entries": entries,
        "malformed_extinf": malformed_extinf,
        "dangling_extinf": pending_extinf is not None,
    }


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
    m3u8_file: Optional[str] = None,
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
        "m3u8_file": m3u8_file,
        "track_count": len(exported_tracks),
        "tracks": exported_tracks,
    }


def verify_album_archive(
    album_dir: Path,
    duration_tolerance: Optional[float] = None,
) -> dict[str, Any]:
    """Read-only archive integrity verifier for split radio show directories.

    Checks:
      1. metadata.json schema and positive finite durations
      2. Track sequence continuity (1..N, contiguous timestamps, no missing/orphan numbered MP3s)
      3. Non-empty audio frames via ffprobe packet count & duration on every track MP3
      4. .cue cuesheet parity (track count, numbering, INDEX 01, TITLE, PERFORMER)
      5. .m3u8 playlist parity (#EXTM3U header, #EXTINF durations, ordered filenames)
      6. Total duration consistency across probed audio, track metadata sum, and broadcast duration
    """
    resolved_dir = album_dir.resolve()
    checks: list[dict[str, Any]] = []
    issues: list[str] = []
    track_reports: list[dict[str, Any]] = []

    def record(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})
        if status == "FAIL":
            issues.append(f"{name}: {detail}")

    if not resolved_dir.exists() or not resolved_dir.is_dir():
        record("album_dir", "FAIL", f"Archive directory not found: {resolved_dir}")
        return {
            "version": VERSION,
            "album_dir": str(resolved_dir),
            "ok": False,
            "track_count": 0,
            "probed_total_duration_seconds": 0.0,
            "expected_total_duration_seconds": 0.0,
            "duration_delta_seconds": 0.0,
            "checks": checks,
            "issues": issues,
            "tracks": track_reports,
        }

    # 1. Load and validate metadata.json
    meta_path = resolved_dir / "metadata.json"
    if not meta_path.is_file():
        record("metadata", "FAIL", f"Missing required metadata.json in {resolved_dir}")
        return {
            "version": VERSION,
            "album_dir": str(resolved_dir),
            "ok": False,
            "track_count": 0,
            "probed_total_duration_seconds": 0.0,
            "expected_total_duration_seconds": 0.0,
            "duration_delta_seconds": 0.0,
            "checks": checks,
            "issues": issues,
            "tracks": track_reports,
        }

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        record("metadata", "FAIL", f"Invalid metadata.json: {exc}")
        return {
            "version": VERSION,
            "album_dir": str(resolved_dir),
            "ok": False,
            "track_count": 0,
            "probed_total_duration_seconds": 0.0,
            "expected_total_duration_seconds": 0.0,
            "duration_delta_seconds": 0.0,
            "checks": checks,
            "issues": issues,
            "tracks": track_reports,
        }

    if not isinstance(meta, dict):
        record("metadata", "FAIL", "metadata.json root must be a JSON object")
        return {
            "version": VERSION,
            "album_dir": str(resolved_dir),
            "ok": False,
            "track_count": 0,
            "probed_total_duration_seconds": 0.0,
            "expected_total_duration_seconds": 0.0,
            "duration_delta_seconds": 0.0,
            "checks": checks,
            "issues": issues,
            "tracks": track_reports,
        }

    raw_tracks = meta.get("tracks")
    raw_count = meta.get("track_count")
    raw_dur = meta.get("duration_seconds")
    meta_ok = (
        isinstance(raw_tracks, list)
        and len(raw_tracks) > 0
        and isinstance(raw_count, int)
        and not isinstance(raw_count, bool)
        and raw_count == len(raw_tracks)
        and isinstance(raw_dur, (int, float))
        and not isinstance(raw_dur, bool)
        and math.isfinite(raw_dur)
        and raw_dur > 0.0
    )
    if not meta_ok:
        record("metadata", "FAIL", "metadata.json missing valid track_count, non-empty tracks[], or positive duration_seconds")
        return {
            "version": VERSION,
            "album_dir": str(resolved_dir),
            "ok": False,
            "track_count": len(raw_tracks) if isinstance(raw_tracks, list) else 0,
            "probed_total_duration_seconds": 0.0,
            "expected_total_duration_seconds": 0.0,
            "duration_delta_seconds": 0.0,
            "checks": checks,
            "issues": issues,
            "tracks": track_reports,
        }

    broadcast_dur = float(raw_dur)
    tracks: list[dict[str, Any]] = raw_tracks
    n_tracks = len(tracks)
    record("metadata", "PASS", f"Loaded metadata.json ({n_tracks} tracks, broadcast={broadcast_dur:.3f}s)")

    # 2. Track sequence & timestamp continuity + filename safety + duplicate rejection
    seq_errors: list[str] = []
    expected_filenames: list[str] = []
    seen_filenames: set[str] = set()
    expected_track_dur_sum = 0.0
    prev_end: Optional[float] = None
    first_start: float = 0.0

    for idx, t in enumerate(tracks, 1):
        if not isinstance(t, dict):
            seq_errors.append(f"track[{idx}] is not a JSON object")
            continue
        tnum = t.get("track_number")
        if isinstance(tnum, bool) or tnum != idx:
            seq_errors.append(f"expected track_number={idx}, got {tnum!r}")
        fname = t.get("filename")
        if not _is_safe_child_filename(resolved_dir, fname):
            seq_errors.append(f"track {idx} has unsafe or invalid filename: {fname!r}")
        elif fname in seen_filenames:
            seq_errors.append(f"track {idx} duplicates filename {fname!r}")
        else:
            seen_filenames.add(fname)
            expected_filenames.append(fname)
        st = t.get("start_seconds")
        en = t.get("end_seconds")
        du = t.get("duration_seconds")
        nums_ok = all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in (st, en, du)
        )
        if not nums_ok:
            seq_errors.append(f"track {idx} has invalid start/end/duration timestamps")
            continue
        st_f, en_f, du_f = float(st), float(en), float(du)
        if idx == 1:
            first_start = st_f
        if st_f < 0.0 or en_f <= st_f or du_f <= 0.0:
            seq_errors.append(f"track {idx} invalid range ({st_f}s -> {en_f}s, dur={du_f}s)")
        elif abs((en_f - st_f) - du_f) > 0.05:
            seq_errors.append(f"track {idx} duration_seconds={du_f}s disagrees with end-start={en_f - st_f:.3f}s")
        if prev_end is not None and abs(st_f - prev_end) > 0.05:
            seq_errors.append(f"track {idx} discontinuity: starts at {st_f:.3f}s after previous end {prev_end:.3f}s")
        prev_end = en_f
        expected_track_dur_sum += du_f

    # Check for unexpected/orphan numbered MP3s in album_dir
    expected_set = set(expected_filenames)
    on_disk_mp3s = sorted(p.name for p in resolved_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mp3")
    extra_mp3s = [name for name in on_disk_mp3s if name not in expected_set]
    if extra_mp3s:
        seq_errors.append(f"unexpected extra MP3 file(s) on disk not in metadata.json: {', '.join(extra_mp3s)}")

    if seq_errors:
        record("track_sequence", "FAIL", "; ".join(seq_errors))
    else:
        record("track_sequence", "PASS", f"Contiguous sequence 01..{n_tracks:02d} with monotonic timestamps and no orphan MP3s")

    # 3. Non-empty audio frames check across every split track
    audio_errors: list[str] = []
    probed_total_dur = 0.0
    total_packets = 0

    for idx, t in enumerate(tracks, 1):
        fname = t.get("filename") if isinstance(t, dict) else None
        raw_exp = t.get("duration_seconds") if isinstance(t, dict) else None
        exp_dur = (
            float(raw_exp)
            if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) and math.isfinite(raw_exp) and raw_exp > 0.0
            else 0.0
        )
        if not _is_safe_child_filename(resolved_dir, fname):
            audio_errors.append(f"track {idx:02d}: unsafe filename")
            track_reports.append({"track_number": idx, "filename": fname, "ok": False, "error": "unsafe filename"})
            continue

        fpath = resolved_dir / fname
        probe = probe_audio_integrity(fpath)
        per_track_tol = max(1.5, exp_dur * 0.08)
        if probe["ok"]:
            probed_total_dur += float(probe["duration_seconds"])
            total_packets += int(probe["packets"])
            if exp_dur > 0.0 and abs(float(probe["duration_seconds"]) - exp_dur) > per_track_tol:
                probe["ok"] = False
                probe["error"] = (
                    f"probed duration {probe['duration_seconds']:.2f}s differs from expected "
                    f"{exp_dur:.2f}s by >{per_track_tol:.2f}s"
                )
        if not probe["ok"]:
            audio_errors.append(f"track {idx:02d} ({fname}): {probe['error']}")

        track_reports.append(
            {
                "track_number": idx,
                "filename": fname,
                "ok": probe["ok"],
                "size_bytes": probe["size_bytes"],
                "packets": probe["packets"],
                "duration_seconds": probe["duration_seconds"],
                "expected_duration_seconds": round(exp_dur, 3),
                "error": probe["error"],
            }
        )

    if audio_errors:
        record("audio_frames", "FAIL", "; ".join(audio_errors))
    else:
        record("audio_frames", "PASS", f"All {n_tracks} tracks contain valid audio frames ({total_packets} total packets, {probed_total_dur:.2f}s)")

    # 4. .cue cuesheet parity
    cue_name = meta.get("cue_file")
    cue_files_on_disk = sorted(p.name for p in resolved_dir.iterdir() if p.is_file() and p.suffix.lower() == ".cue")
    if cue_name is None and not cue_files_on_disk:
        record("cue_parity", "SKIP", "Cuesheet disabled in metadata.json and no .cue present")
    else:
        cue_errors: list[str] = []
        target_cue_name = cue_name if cue_name is not None else (cue_files_on_disk[0] if len(cue_files_on_disk) == 1 else "")
        if not _is_safe_child_filename(resolved_dir, target_cue_name):
            cue_errors.append(f"invalid or ambiguous cue_file: {cue_name!r}")
        else:
            cue_path = resolved_dir / target_cue_name
            if not cue_path.is_file():
                cue_errors.append(f"missing cuesheet: {target_cue_name}")
            else:
                try:
                    parsed_cue = parse_cuesheet(cue_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError) as exc:
                    cue_errors.append(f"could not read UTF-8 cuesheet {target_cue_name}: {exc}")
                    parsed_cue = None
                if parsed_cue is not None:
                    if not parsed_cue["audio_file"]:
                        cue_errors.append(f"{target_cue_name} missing FILE directive")
                    else:
                        src_file = meta.get("source_file")
                        if isinstance(src_file, str) and src_file.strip():
                            exp_audio_file = escape_cue_string(src_file)
                            if parsed_cue["audio_file"] != exp_audio_file:
                                cue_errors.append(
                                    f"{target_cue_name} FILE {parsed_cue['audio_file']!r} != metadata source_file {exp_audio_file!r}"
                                )
                    cue_tracks = parsed_cue["tracks"]
                    if len(cue_tracks) != n_tracks:
                        cue_errors.append(f"{target_cue_name} has {len(cue_tracks)} tracks, metadata has {n_tracks}")
                    else:
                        for idx, (ct, mt) in enumerate(zip(cue_tracks, tracks), 1):
                            if not isinstance(mt, dict):
                                cue_errors.append(f"CUE track {idx:02d} cannot match non-object metadata track[{idx}]")
                                continue
                            if ct["track_number"] != idx:
                                cue_errors.append(f"CUE track #{idx} numbered {ct['track_number']}")
                            if ct["index_01"] != mt.get("cue_index"):
                                cue_errors.append(f"CUE track {idx:02d} INDEX 01 {ct['index_01']!r} != metadata {mt.get('cue_index')!r}")
                            exp_title = escape_cue_string(mt.get("song", ""))
                            exp_perf = escape_cue_string(mt.get("artist", ""))
                            if ct["title"] != exp_title:
                                cue_errors.append(f"CUE track {idx:02d} TITLE mismatch ({ct['title']!r} != {exp_title!r})")
                            if ct["performer"] != exp_perf:
                                cue_errors.append(f"CUE track {idx:02d} PERFORMER mismatch ({ct['performer']!r} != {exp_perf!r})")
        if cue_errors:
            record("cue_parity", "FAIL", "; ".join(cue_errors))
        else:
            record("cue_parity", "PASS", f"{target_cue_name} matches metadata.json ({n_tracks} tracks, INDEX 01 & titles verified)")

    # 5. .m3u8 playlist parity
    m3u8_name = meta.get("m3u8_file")
    m3u8_files_on_disk = sorted(p.name for p in resolved_dir.iterdir() if p.is_file() and p.suffix.lower() == ".m3u8")
    if m3u8_name is None and not m3u8_files_on_disk:
        record("m3u8_parity", "SKIP", "M3U8 playlist disabled in metadata.json and no .m3u8 present")
    else:
        m3u_errors: list[str] = []
        target_m3u = m3u8_name if m3u8_name is not None else (m3u8_files_on_disk[0] if len(m3u8_files_on_disk) == 1 else "")
        if not _is_safe_child_filename(resolved_dir, target_m3u):
            m3u_errors.append(f"invalid or ambiguous m3u8_file: {m3u8_name!r}")
        else:
            m3u_path = resolved_dir / target_m3u
            if not m3u_path.is_file():
                m3u_errors.append(f"missing playlist: {target_m3u}")
            else:
                try:
                    parsed_m3u = parse_m3u8(m3u_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError) as exc:
                    m3u_errors.append(f"could not read UTF-8 playlist {target_m3u}: {exc}")
                    parsed_m3u = {"has_header": False, "entries": [], "malformed_extinf": [], "dangling_extinf": False}

                if not parsed_m3u["has_header"]:
                    m3u_errors.append(f"{target_m3u} missing #EXTM3U header")
                if parsed_m3u["malformed_extinf"]:
                    m3u_errors.append(f"{target_m3u} has malformed #EXTINF directive(s)")
                if parsed_m3u["dangling_extinf"]:
                    m3u_errors.append(f"{target_m3u} has trailing #EXTINF without filename")

                entries = parsed_m3u["entries"]
                if len(entries) != n_tracks:
                    m3u_errors.append(f"{target_m3u} has {len(entries)} entries, metadata has {n_tracks}")
                else:
                    for idx, (me, mt) in enumerate(zip(entries, tracks), 1):
                        if not isinstance(mt, dict):
                            m3u_errors.append(f"M3U8 entry {idx:02d} cannot match non-object metadata track[{idx}]")
                            continue
                        if not _is_safe_child_filename(resolved_dir, me["filename"]):
                            m3u_errors.append(f"M3U8 entry {idx:02d} unsafe path: {me['filename']!r}")
                        elif me["filename"] != mt.get("filename"):
                            m3u_errors.append(f"M3U8 entry {idx:02d} filename {me['filename']!r} != metadata {mt.get('filename')!r}")
                        elif not (resolved_dir / me["filename"]).is_file():
                            m3u_errors.append(f"M3U8 entry {idx:02d} references missing file: {me['filename']}")
                        if not me["has_extinf"]:
                            m3u_errors.append(f"M3U8 entry {idx:02d} missing #EXTINF metadata")
                        else:
                            raw_mt_dur = mt.get("duration_seconds")
                            if isinstance(raw_mt_dur, bool) or not isinstance(raw_mt_dur, (int, float)) or not math.isfinite(raw_mt_dur):
                                m3u_errors.append(f"M3U8 entry {idx:02d} metadata has invalid duration_seconds: {raw_mt_dur!r}")
                            else:
                                exp_int = max(0, int(math.floor(float(raw_mt_dur) + 0.5)))
                                if abs(int(me["duration_seconds"]) - exp_int) > 1:
                                    m3u_errors.append(
                                        f"M3U8 entry {idx:02d} #EXTINF duration {me['duration_seconds']}s != expected {exp_int}s"
                                    )
        if m3u_errors:
            record("m3u8_parity", "FAIL", "; ".join(m3u_errors))
        else:
            record("m3u8_parity", "PASS", f"{target_m3u} matches metadata.json ({n_tracks} UTF-8 #EXTINF entries verified)")

    # 6. Total duration consistency
    tol = max(3.0, 0.25 * n_tracks) if duration_tolerance is None else float(duration_tolerance)
    dur_delta_tracks = abs(probed_total_dur - expected_track_dur_sum)
    dur_delta_broadcast = abs((first_start + probed_total_dur) - broadcast_dur)
    dur_errors: list[str] = []
    if dur_delta_tracks > tol:
        dur_errors.append(
            f"probed track sum {probed_total_dur:.2f}s differs from metadata track sum {expected_track_dur_sum:.2f}s "
            f"(delta={dur_delta_tracks:.2f}s > tol={tol:.2f}s)"
        )
    if dur_delta_broadcast > tol:
        dur_errors.append(
            f"covered duration {first_start + probed_total_dur:.2f}s differs from broadcast duration {broadcast_dur:.2f}s "
            f"(delta={dur_delta_broadcast:.2f}s > tol={tol:.2f}s)"
        )
    if dur_errors:
        record("duration_consistency", "FAIL", "; ".join(dur_errors))
    else:
        record(
            "duration_consistency",
            "PASS",
            f"probed={probed_total_dur:.2f}s vs expected={expected_track_dur_sum:.2f}s "
            f"(broadcast={broadcast_dur:.2f}s, delta={max(dur_delta_tracks, dur_delta_broadcast):.2f}s <= {tol:.2f}s)",
        )

    ok = len(issues) == 0
    return {
        "version": VERSION,
        "album_dir": str(resolved_dir),
        "ok": ok,
        "track_count": n_tracks,
        "probed_total_duration_seconds": round(probed_total_dur, 3),
        "expected_total_duration_seconds": round(expected_track_dur_sum, 3),
        "broadcast_duration_seconds": round(broadcast_dur, 3),
        "duration_delta_seconds": round(max(dur_delta_tracks, dur_delta_broadcast), 3),
        "duration_tolerance_seconds": round(tol, 3),
        "checks": checks,
        "issues": issues,
        "tracks": track_reports,
    }


def run_verify(album_dir: Path, as_json: bool = False, duration_tolerance: Optional[float] = None) -> int:
    if duration_tolerance is not None and (not math.isfinite(duration_tolerance) or duration_tolerance < 0.0):
        msg = f"--duration-tolerance must be a finite non-negative number (got {duration_tolerance!r})"
        if as_json:
            print(json.dumps({"version": VERSION, "ok": False, "error": msg, "checks": [], "issues": [msg]}, indent=2))
        else:
            print(f"Error: {msg}", file=sys.stderr)
        return 2

    report = verify_album_archive(album_dir, duration_tolerance=duration_tolerance)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"spinitron-radio-archiver v{VERSION} verify: {report['album_dir']}")
        for c in report["checks"]:
            print(f"  [{c['status']:4s}] {c['name']}: {c['detail']}")
        print(f"Overall: {'PASS' if report['ok'] else 'FAIL'} ({report['track_count']} track(s), {report['probed_total_duration_seconds']:.2f}s)")
    return 0 if report["ok"] else 1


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
    # Validate required split args & numeric flags
    missing = [flag for flag, val in (("--input", args.input), ("--date", args.date), ("--output-dir", args.output_dir)) if not val]
    if missing:
        print(f"Error: Missing required argument(s): {', '.join(missing)} (or pass --verify <album_dir>)", file=sys.stderr)
        return 2

    if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0.0):
        print(f"Error: --duration must be a finite positive number (got {args.duration!r})", file=sys.stderr)
        return 2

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
    base_stem = f"{sanitize(args.show_name, 80)} - {args.date}"

    cue_path: Optional[Path] = None
    if not args.no_cue:
        cue_path = Path(args.cue_out).resolve() if args.cue_out else (album_dir / f"{base_stem}.cue")

    m3u8_path: Optional[Path] = None
    if not args.no_m3u8:
        m3u8_path = Path(args.m3u8_out).resolve() if args.m3u8_out else (album_dir / f"{base_stem}.m3u8")

    meta_path: Optional[Path] = None
    if not args.no_metadata:
        meta_path = Path(args.metadata_out).resolve() if args.metadata_out else (album_dir / "metadata.json")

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
        cue_file=cue_path.name if (cue_path is not None and cue_path.parent == album_dir) else None,
        m3u8_file=m3u8_path.name if (m3u8_path is not None and m3u8_path.parent == album_dir) else None,
    )

    if args.dry_run:
        if args.json:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "output_dir": str(album_dir),
                        "cue_path": str(cue_path) if cue_path else None,
                        "m3u8_path": str(m3u8_path) if m3u8_path else None,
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

    if m3u8_path is not None:
        m3u8_content = generate_m3u8(
            tracks=final_tracks,
            show_name=args.show_name,
            album_name=album_name,
            date=args.date,
            station=args.station,
            dj=args.artist,
        )
        atomic_write_text(m3u8_path, m3u8_content)
        print(f"Wrote playlist: {m3u8_path}")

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
                tmp_mp3 = album_dir / f".{fname}.tmp.{os.getpid()}"
                try:
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-nostdin",
                            "-ss", str(t["start"]), "-to", str(t["end"]),
                            "-i", str(full_file), "-c", "copy", "-f", "mp3", str(tmp_mp3),
                        ],
                        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    tag_file(
                        tmp_mp3,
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
                    os.replace(tmp_mp3, out_path)
                except Exception:
                    tmp_mp3.unlink(missing_ok=True)
                    raise
            else:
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
        description="Split radio archive MP3s into tagged tracks, export CUE/M3U8/JSON metadata, or verify split archives."
    )
    parser.add_argument("--version", "-V", action="version", version=f"spinitron-radio-archiver v{VERSION}")
    parser.add_argument("--verify", metavar="ALBUM_DIR", default="", help="Verify integrity of a split album directory (read-only)")
    parser.add_argument(
        "--duration-tolerance",
        type=float,
        default=None,
        help="Optional duration tolerance in seconds for --verify (default: max(3.0, 0.25 * tracks))",
    )
    parser.add_argument("--input", "-i", default="", help="Path to full broadcast MP3")
    parser.add_argument("--date", "-d", default="", help="Broadcast date (YYYY-MM-DD)")
    parser.add_argument("--output-dir", "-o", default="", help="Directory to write numbered track MP3s & exports")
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
    parser.add_argument("--m3u8-out", default="", help="Explicit output path for UTF-8 .m3u8 playlist")
    parser.add_argument("--no-m3u8", action="store_true", help="Disable UTF-8 .m3u8 playlist export")
    parser.add_argument("--metadata-out", default="", help="Explicit output path for JSON metadata export")
    parser.add_argument("--no-metadata", action="store_true", help="Disable JSON metadata export")
    parser.add_argument("--cue-only", action="store_true", help="Write .cue, .m3u8 & metadata.json without splitting MP3s")
    parser.add_argument("--duration", type=float, default=None, help="Explicit broadcast duration in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Compute alignment without writing files or running ffmpeg")
    parser.add_argument("--json", action="store_true", help="Emit --dry-run or --verify output as JSON")
    parser.add_argument("--plex-host", default="", help="Optional Plex server host/IP to refresh")
    parser.add_argument("--plex-section", default="", help="Optional Plex library section ID")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verify:
        conflicts = [
            flag for flag, val in (
                ("--input", args.input),
                ("--date", args.date),
                ("--output-dir", args.output_dir),
                ("--spins-file", args.spins_file),
                ("--spinitron-url", args.spinitron_url),
                ("--cue-only", args.cue_only),
                ("--dry-run", args.dry_run),
            )
            if val
        ]
        if conflicts:
            msg = f"--verify cannot be combined with split flag(s): {', '.join(conflicts)}"
            if args.json:
                print(json.dumps({"version": VERSION, "ok": False, "error": msg, "checks": [], "issues": [msg]}, indent=2))
            else:
                print(f"Error: {msg}", file=sys.stderr)
            return 2
        return run_verify(Path(args.verify), as_json=args.json, duration_tolerance=args.duration_tolerance)
    try:
        return split_broadcast(args)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

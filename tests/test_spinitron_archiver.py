#!/usr/bin/env python3
"""Unit and integration tests for spinitron-radio-archiver (v1.4.0)."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from mutagen.id3 import ID3

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import split_broadcast as sb  # noqa: E402


def make_test_mp3(path: Path, duration_sec: float = 2.0, freq_hz: int = 440) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq_hz}:duration={duration_sec}",
            "-c:a", "libmp3lame", "-b:a", "128k", str(path),
        ],
        check=True,
    )


class TestSpinitronParsingAndAlignment(unittest.TestCase):
    def test_parse_spins_html_double_code_block_and_order(self):
        html_doc = (
            "<html><body>"
            "<code>{\"meta\": \"header\"}</code>"
            "<code>{\"items\": ["
            "{\"start\": \"2026-05-01T10:12:00-0500\", \"artist\": \"Art Blakey\", \"song\": \"Moanin'\"},"
            "{\"start\": \"2026-05-01T10:02:00-0500\", \"artist\": \"Miles Davis\", \"song\": \"So What\"}"
            "]}</code>"
            "</body></html>"
        )
        spins = sb.parse_spins_payload(html_doc)
        self.assertEqual(len(spins), 2)
        self.assertEqual(spins[0]["artist"], "Miles Davis")
        self.assertEqual(spins[1]["artist"], "Art Blakey")

    def test_parse_spins_html_escaped_and_already_ascending(self):
        html_doc = (
            "<code>{&quot;items&quot;: ["
            "{&quot;start&quot;: &quot;2026-05-01T15:01:00Z&quot;, &quot;artist&quot;: &quot;A&quot;, &quot;song&quot;: &quot;One&quot;},"
            "{&quot;start&quot;: &quot;2026-05-01T15:05:00Z&quot;, &quot;artist&quot;: &quot;B&quot;, &quot;song&quot;: &quot;Two&quot;}"
            "]}</code>"
        )
        spins = sb.parse_spins_payload(html_doc)
        self.assertEqual([s["song"] for s in spins], ["One", "Two"])

    def test_align_tracks_intro_merge_clamp_and_eof_skip(self):
        b_start = sb.parse_iso_timestamp("2026-05-01T10:00:00-0500")
        spins = [
            # Starts 45s after broadcast start -> triggers DJ intro segment
            {"start": "2026-05-01T10:00:45-0500", "artist": "Miles Davis", "song": "So What", "release": "Kind of Blue", "label": "Columbia"},
            # Within 2s -> merged into track 1
            {"start": "2026-05-01T10:00:47-0500", "artist": "John Coltrane", "song": "So What (Reprise)"},
            # Normal second song
            {"start": "2026-05-01T10:05:00-0500", "artist": "Nina Simone", "song": "Sinnerman"},
            # Past file duration (600s) -> skipped cleanly
            {"start": "2026-05-01T10:15:00-0500", "artist": "Late Ghost", "song": "Past EOF"},
        ]
        tracks = sb.align_tracks(spins, b_start, file_duration=600.0, host_artist="DJ Test")
        self.assertEqual(len(tracks), 3)
        self.assertEqual(tracks[0]["song"], "Show Opening & DJ Intro")
        self.assertEqual(tracks[0]["start"], 0.0)
        self.assertEqual(tracks[0]["end"], 45.0)
        self.assertEqual(tracks[1]["artist"], "Miles Davis / John Coltrane")
        self.assertEqual(tracks[1]["release"], "Kind of Blue")
        self.assertEqual(tracks[1]["start"], 45.0)
        self.assertEqual(tracks[1]["end"], 300.0)
        self.assertEqual(tracks[2]["artist"], "Nina Simone")
        self.assertEqual(tracks[2]["end"], 600.0)

    def test_parse_spins_skips_malformed_timestamps_without_crashing(self):
        payload = json.dumps(
            {
                "items": [
                    {"start": "2026-05-01T10:05:00-0500", "artist": "Good Artist", "song": "Good Song"},
                    {"start": "2026-05-01T10:06:00", "artist": "Missing TZ", "song": "Broken"},
                    {"start": "not-a-timestamp", "artist": "Bad", "song": "Corrupt"},
                ]
            }
        )
        spins = sb.parse_spins_payload(payload)
        self.assertEqual(len(spins), 1)
        self.assertEqual(spins[0]["song"], "Good Song")

        b_start = sb.parse_iso_timestamp("2026-05-01T10:00:00-0500")
        tracks = sb.align_tracks(
            [
                {"start": "bad-ts", "artist": "Skip Me", "song": "Oops"},
                {"start": "2026-05-01T10:00:05-0500", "artist": "Valid", "song": "Keeper"},
            ],
            b_start,
            file_duration=120.0,
        )
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["song"], "Keeper")

    def test_align_tracks_negative_pre_show_offsets_do_not_overlap(self):
        b_start = sb.parse_iso_timestamp("2026-05-01T10:00:00-0500")
        spins = [
            {"start": "2026-05-01T09:58:00-0500", "artist": "Prev A", "song": "Early 1"},
            {"start": "2026-05-01T09:59:30-0500", "artist": "Prev B", "song": "Early 2"},
            {"start": "2026-05-01T10:03:00-0500", "artist": "Next C", "song": "On Time"},
        ]
        tracks = sb.align_tracks(spins, b_start, file_duration=600.0)
        self.assertEqual(len(tracks), 2)
        self.assertEqual(tracks[0]["start"], 0.0)
        self.assertEqual(tracks[0]["end"], 180.0)
        self.assertEqual(tracks[1]["start"], 180.0)
        self.assertEqual(tracks[1]["end"], 600.0)


class TestCuesheetAndMetadata(unittest.TestCase):
    def test_format_cue_timestamp_boundaries(self):
        self.assertEqual(sb.format_cue_timestamp(0.0), "00:00:00")
        self.assertEqual(sb.format_cue_timestamp(61.5), "01:01:38")
        # Rounding near 60s must carry cleanly rather than emitting :75
        self.assertEqual(sb.format_cue_timestamp(59.999), "01:00:00")
        # Over 99 minutes (e.g. 2-hour radio show)
        self.assertEqual(sb.format_cue_timestamp(7205.0), "120:05:00")

    def test_generate_cuesheet_escaping_and_structure(self):
        tracks = [
            {"start": 0.0, "end": 45.0, "artist": 'DJ "Vinyl"\nSpin', "song": "Intro", "release": "", "label": ""},
            {"start": 45.0, "end": 300.0, "artist": "Herbie Hancock", "song": "Chameleon", "release": "Head Hunters", "label": "Columbia"},
        ]
        cue = sb.generate_cuesheet(
            tracks=tracks,
            audio_filename="Jazz Night - 2026-05-01.mp3",
            show_name="Jazz Night",
            album_name="Jazz Night (2026-05-01)",
            date="2026-05-01",
            station="WYXR 91.7 FM",
            dj="Host",
            genre="Jazz",
        )
        self.assertIn('REM GENRE "Jazz"', cue)
        self.assertIn('FILE "Jazz Night - 2026-05-01.mp3" MP3', cue)
        self.assertIn("  TRACK 01 AUDIO", cue)
        self.assertIn("    PERFORMER \"DJ 'Vinyl' Spin\"", cue)
        self.assertIn("  TRACK 02 AUDIO", cue)
        self.assertIn('    REM ALBUM "Head Hunters"', cue)
        self.assertIn("    INDEX 01 00:45:00", cue)

    def test_end_to_end_split_and_exports(self):
        with tempfile.TemporaryDirectory(prefix="spinitron_test_") as td:
            tmp = Path(td)
            src_mp3 = tmp / "Show - 2026-05-01.mp3"
            make_test_mp3(src_mp3, duration_sec=8.0, freq_hz=440)

            spins_json = tmp / "spins.json"
            spins_json.write_text(
                json.dumps(
                    {
                        "items": [
                            {"start": "2026-05-01T10:00:04-0500", "artist": "Artist Two", "song": "Song Two", "label": "Blue Note"},
                            {"start": "2026-05-01T10:00:00-0500", "artist": "Artist One", "song": "Song One"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out_dir = tmp / "split_out"

            # Dry-run JSON probe first
            dry = subprocess.run(
                [
                    sys.executable, str(REPO_DIR / "split_broadcast.py"),
                    "--input", str(src_mp3),
                    "--date", "2026-05-01",
                    "--start-time", "10:00:00",
                    "--tz-offset", "-0500",
                    "--spins-file", str(spins_json),
                    "--output-dir", str(out_dir),
                    "--show-name", "Gravity Test",
                    "--station", "WYXR Test",
                    "--dry-run", "--json",
                ],
                capture_output=True, text=True, check=True,
            )
            dry_payload = json.loads(dry.stdout)
            self.assertTrue(dry_payload["dry_run"])
            self.assertEqual(dry_payload["metadata"]["track_count"], 2)
            self.assertFalse(out_dir.exists())

            # Cover art already placed inside output_dir must not trigger SameFileError
            same_cover = out_dir / "cover.jpg"
            same_cover.parent.mkdir(parents=True, exist_ok=True)
            same_cover.write_bytes(b"\xff\xd8\xff\xe0fakejpg")

            # Real split + cuesheet + metadata export
            subprocess.run(
                [
                    sys.executable, str(REPO_DIR / "split_broadcast.py"),
                    "--input", str(src_mp3),
                    "--date", "2026-05-01",
                    "--start-time", "10:00:00",
                    "--tz-offset", "-0500",
                    "--spins-file", str(spins_json),
                    "--output-dir", str(out_dir),
                    "--cover", str(same_cover),
                    "--show-name", "Gravity Test",
                    "--station", "WYXR Test",
                    "--artist", "DJ Tester",
                ],
                capture_output=True, text=True, check=True,
            )

            cue_file = out_dir / "Gravity Test - 2026-05-01.cue"
            meta_file = out_dir / "metadata.json"
            self.assertTrue(cue_file.exists())
            self.assertTrue(meta_file.exists())

            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(meta["track_count"], 2)
            self.assertEqual(meta["tracks"][1]["label"], "Blue Note")

            mp3s = sorted(out_dir.glob("*.mp3"))
            self.assertEqual(len(mp3s), 2)
            tags = ID3(str(mp3s[0]))
            self.assertEqual(str(tags["TIT2"]), "Song One")
            self.assertEqual(str(tags["TPE1"]), "Artist One")
            self.assertEqual(str(tags["TRCK"]), "1/2")

    def test_split_broadcast_rejects_bad_date(self):
        res = subprocess.run(
            [
                sys.executable, str(REPO_DIR / "split_broadcast.py"),
                "--input", "/tmp/nonexistent.mp3",
                "--date", "2026-99-99",
                "--output-dir", "/tmp/out",
                "--dry-run",
            ],
            capture_output=True, text=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Invalid date", res.stderr)


class TestRecordShowShell(unittest.TestCase):
    SCRIPT = REPO_DIR / "record_show.sh"

    def test_help_and_version(self):
        h = subprocess.run(["bash", str(self.SCRIPT), "--help"], capture_output=True, text=True, check=True)
        self.assertIn("--max-reconnects", h.stdout)
        v = subprocess.run(["bash", str(self.SCRIPT), "--version"], capture_output=True, text=True, check=True)
        self.assertIn("v1.4.0", v.stdout)

    def test_dry_run_json_and_flag_validation(self):
        with tempfile.TemporaryDirectory(prefix="record_flags_") as td:
            tmp = Path(td)
            conf = tmp / "test.conf"
            conf.write_text(
                f'SHOW_NAME="Midnight Wax"\n'
                f'DJ_NAME="DJ Crate"\n'
                f'STATION_NAME="WKCR"\n'
                f'STREAM_URL="https://example.invalid/live.mp3"\n'
                f'RECORD_SECONDS="3600"\n'
                f'LIBRARY_DIR="{tmp / "lib"}"\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                ["bash", str(self.SCRIPT), str(conf), "--live", "--dry-run", "--json", "--max-reconnects", "7", "2026-05-02"],
                capture_output=True, text=True, check=True,
            )
            plan = json.loads(res.stdout)
            self.assertEqual(plan["mode"], "live")
            self.assertEqual(plan["air_date"], "2026-05-02")
            self.assertEqual(plan["max_reconnects"], 7)
            self.assertFalse((tmp / "lib").exists())

            # Missing config file should fail loudly
            bad_conf = subprocess.run(
                ["bash", str(self.SCRIPT), str(tmp / "does_not_exist.conf")],
                capture_output=True, text=True,
            )
            self.assertNotEqual(bad_conf.returncode, 0)
            self.assertIn("Config file not found", bad_conf.stderr)

            # Double-dash separator must still parse positional conf + date cleanly
            dd = subprocess.run(
                ["bash", str(self.SCRIPT), "--live", "--dry-run", "--json", "--", str(conf), "2026-05-05"],
                capture_output=True, text=True, check=True,
            )
            dd_plan = json.loads(dd.stdout)
            self.assertEqual(dd_plan["show_name"], "Midnight Wax")
            self.assertEqual(dd_plan["air_date"], "2026-05-05")

            # Invalid RW_TIMEOUT_US must be rejected
            bad_rw = subprocess.run(
                ["bash", str(self.SCRIPT), str(conf), "--dry-run"],
                capture_output=True, text=True,
                env=dict(os.environ, RW_TIMEOUT_US="notanumber"),
            )
            self.assertNotEqual(bad_rw.returncode, 0)
            self.assertIn("RW_TIMEOUT_US", bad_rw.stderr)

            # Invalid date should fail loudly
            bad_date = subprocess.run(
                ["bash", str(self.SCRIPT), str(conf), "--dry-run", "2026-02-30"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(bad_date.returncode, 0)
            self.assertIn("Invalid AIR_DATE", bad_date.stderr)

    def test_stream_reconnect_segment_concatenation(self):
        """Simulate an Icecast drop mid-broadcast and verify seamless multi-segment recovery."""
        with tempfile.TemporaryDirectory(prefix="record_reconnect_") as td:
            tmp = Path(td)
            seg1_src = tmp / "src_seg1.mp3"
            seg2_src = tmp / "src_seg2.mp3"
            make_test_mp3(seg1_src, duration_sec=2.0, freq_hz=440)
            make_test_mp3(seg2_src, duration_sec=2.0, freq_hz=660)

            counter_file = tmp / "attempt.count"
            real_ffmpeg = subprocess.run(["which", "ffmpeg"], capture_output=True, text=True, check=True).stdout.strip()

            fake_ffmpeg = tmp / "fake_ffmpeg.sh"
            fake_ffmpeg.write_text(
                f"""#!/usr/bin/env bash
set -euo pipefail
# Pass through concat and tagging invocations to real ffmpeg
for arg in "$@"; do
    if [[ "$arg" == "concat" || "$arg" == "-id3v2_version" ]]; then
        exec "{real_ffmpeg}" "$@"
    fi
done
# Live capture mock: 1st call writes seg1 & exits 1 (Icecast drop), 2nd call writes seg2 & exits 0
out_file="${{@: -1}}"
n=0
if [[ -f "{counter_file}" ]]; then
    n="$(cat "{counter_file}")"
fi
n=$((n + 1))
echo "$n" > "{counter_file}"
if (( n == 1 )); then
    cp "{seg1_src}" "$out_file"
    exit 1
else
    cp "{seg2_src}" "$out_file"
    exit 0
fi
""",
                encoding="utf-8",
            )
            fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)

            conf = tmp / "live.conf"
            lib_dir = tmp / "library"
            conf.write_text(
                f'SHOW_NAME="Drop Recovery Show"\n'
                f'DJ_NAME="DJ Resilient"\n'
                f'STATION_NAME="Test FM"\n'
                f'STREAM_URL="https://stream.example.invalid/live"\n'
                f'RECORD_SECONDS="4"\n'
                f'MAX_RECONNECTS="3"\n'
                f'RECONNECT_DELAY="0"\n'
                f'LIBRARY_DIR="{lib_dir}"\n',
                encoding="utf-8",
            )

            env = dict(os.environ, FFMPEG_BIN=str(fake_ffmpeg))
            res = subprocess.run(
                ["bash", str(self.SCRIPT), str(conf), "--live", "2026-05-03"],
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertIn("Concatenating 2 recovered stream segments", res.stdout)
            final_mp3 = lib_dir / "Drop Recovery Show" / "Full Broadcasts" / "Drop Recovery Show - 2026-05-03.mp3"
            self.assertTrue(final_mp3.exists())

            dur = sb.get_file_duration(final_mp3)
            self.assertGreater(dur, 3.5)
            self.assertLess(dur, 4.6)

            tags = ID3(str(final_mp3))
            self.assertEqual(str(tags["TIT2"]), "Drop Recovery Show - 2026-05-03")
            self.assertEqual(str(tags["TPUB"]), "Test FM")

    def test_total_capture_failure_exits_nonzero(self):
        with tempfile.TemporaryDirectory(prefix="record_fail_") as td:
            tmp = Path(td)
            failing_ffmpeg = tmp / "fail_ffmpeg.sh"
            failing_ffmpeg.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            failing_ffmpeg.chmod(failing_ffmpeg.stat().st_mode | stat.S_IXUSR)

            conf = tmp / "fail.conf"
            conf.write_text(
                f'SHOW_NAME="Fail Show"\n'
                f'STREAM_URL="https://stream.example.invalid/dead"\n'
                f'RECORD_SECONDS="5"\n'
                f'MAX_RECONNECTS="1"\n'
                f'RECONNECT_DELAY="0"\n'
                f'LIBRARY_DIR="{tmp / "lib"}"\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                ["bash", str(self.SCRIPT), str(conf), "--live", "2026-05-04"],
                capture_output=True, text=True,
                env=dict(os.environ, FFMPEG_BIN=str(failing_ffmpeg)),
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("0 valid audio segments captured", res.stderr)

    def test_corrupt_zero_duration_segment_is_discarded_before_concat(self):
        """A >=MIN_SEGMENT_BYTES garbage blob with 0.000s duration must be discarded, not concatenated."""
        with tempfile.TemporaryDirectory(prefix="record_corrupt_seg_") as td:
            tmp = Path(td)
            good_src = tmp / "good.mp3"
            make_test_mp3(good_src, duration_sec=3.0, freq_hz=440)
            counter_file = tmp / "corrupt.count"
            real_ffmpeg = subprocess.run(["which", "ffmpeg"], capture_output=True, text=True, check=True).stdout.strip()

            fake_ffmpeg = tmp / "corrupt_then_good.sh"
            fake_ffmpeg.write_text(
                f"""#!/usr/bin/env bash
set -euo pipefail
for arg in "$@"; do
    if [[ "$arg" == "concat" || "$arg" == "-id3v2_version" ]]; then
        exec "{real_ffmpeg}" "$@"
    fi
done
out_file="${{@: -1}}"
n=0
[[ -f "{counter_file}" ]] && n="$(cat "{counter_file}")"
n=$((n + 1))
echo "$n" > "{counter_file}"
if (( n == 1 )); then
    # Write 4096 bytes of non-MP3 garbage so size >= MIN_SEGMENT_BYTES but ffprobe duration is 0
    python3 -c "import sys; sys.stdout.buffer.write(b'NOTANMP3' * 512)" > "$out_file"
    exit 1
else
    cp "{good_src}" "$out_file"
    exit 0
fi
""",
                encoding="utf-8",
            )
            fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)

            conf = tmp / "corrupt.conf"
            lib_dir = tmp / "lib"
            conf.write_text(
                f'SHOW_NAME="Corrupt Guard Show"\n'
                f'STREAM_URL="https://stream.example.invalid/live"\n'
                f'RECORD_SECONDS="3"\n'
                f'MAX_RECONNECTS="3"\n'
                f'RECONNECT_DELAY="0"\n'
                f'LIBRARY_DIR="{lib_dir}"\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                ["bash", str(self.SCRIPT), str(conf), "--live", "2026-05-06"],
                capture_output=True, text=True,
                env=dict(os.environ, FFMPEG_BIN=str(fake_ffmpeg)),
                check=True,
            )
            self.assertIn("Discarded corrupt/zero-duration segment", res.stdout)
            final_mp3 = lib_dir / "Corrupt Guard Show" / "Full Broadcasts" / "Corrupt Guard Show - 2026-05-06.mp3"
            self.assertTrue(final_mp3.exists())
            self.assertGreater(sb.get_file_duration(final_mp3), 2.5)


if __name__ == "__main__":
    unittest.main()

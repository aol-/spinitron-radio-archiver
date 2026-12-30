#!/usr/bin/env bash
set -euo pipefail

# Config-driven live stream / archive radio show recorder & ID3 tagger.
# Usage: record_show.sh [/path/to/show.conf] [OPTIONS] [YYYY-MM-DD]

VERSION="1.5.0"

usage() {
    cat <<'EOF'
Usage: record_show.sh [CONFIG_FILE] [OPTIONS] [YYYY-MM-DD]

Config-driven radio broadcast archiver with on-demand archive fetching,
Icecast reconnect segment concatenation resilience, ID3v2.3 tagging,
and optional Spinitron track splitting + CUE/M3U8/metadata export.

Options:
  -h, --help                Show this help message and exit
  -V, --version             Show version and exit
  -c, --config FILE         Explicit config file path
      --live                Force live stream capture instead of archive lookup
      --date YYYY-MM-DD     Broadcast air date (overrides positional date)
      --dry-run             Resolve config and print execution plan without recording
      --json                Output --dry-run plan as JSON
      --max-reconnects N    Max live stream reconnect attempts (default: 20)
      --reconnect-delay N   Seconds to wait between reconnect attempts (default: 3)
      --no-cue              Disable .cue sheet generation when splitting playlists
      --no-m3u8             Disable UTF-8 .m3u8 playlist generation when splitting playlists
EOF
}

CONF_FILE=""
MODE="auto"
AIR_DATE_ARG=""
DRY_RUN=0
JSON_OUTPUT=0
CLI_MAX_RECONNECTS=""
CLI_RECONNECT_DELAY=""
NO_CUE=0
NO_M3U8=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help)
            usage
            exit 0
            ;;
        -V|--version)
            echo "spinitron-radio-archiver v${VERSION}"
            exit 0
            ;;
        -c|--config)
            [[ $# -ge 2 ]] || { echo "Error: $1 requires a file path." >&2; exit 2; }
            CONF_FILE="$2"
            shift 2
            ;;
        --live)
            MODE="--live"
            shift
            ;;
        --date)
            [[ $# -ge 2 ]] || { echo "Error: --date requires YYYY-MM-DD." >&2; exit 2; }
            AIR_DATE_ARG="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --json)
            JSON_OUTPUT=1
            shift
            ;;
        --max-reconnects)
            [[ $# -ge 2 ]] || { echo "Error: --max-reconnects requires an integer." >&2; exit 2; }
            CLI_MAX_RECONNECTS="$2"
            shift 2
            ;;
        --reconnect-delay)
            [[ $# -ge 2 ]] || { echo "Error: --reconnect-delay requires an integer." >&2; exit 2; }
            CLI_RECONNECT_DELAY="$2"
            shift 2
            ;;
        --no-cue)
            NO_CUE=1
            shift
            ;;
        --no-m3u8)
            NO_M3U8=1
            shift
            ;;
        --)
            shift
            while [[ $# -gt 0 ]]; do
                if [[ -z "$AIR_DATE_ARG" && "$1" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
                    AIR_DATE_ARG="$1"
                elif [[ -z "$CONF_FILE" ]]; then
                    CONF_FILE="$1"
                elif [[ -z "$AIR_DATE_ARG" ]]; then
                    AIR_DATE_ARG="$1"
                else
                    echo "Error: Unexpected positional argument: $1" >&2
                    exit 2
                fi
                shift
            done
            break
            ;;
        -*)
            echo "Error: Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
        *)
            if [[ -z "$AIR_DATE_ARG" && "$1" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
                AIR_DATE_ARG="$1"
            elif [[ -z "$CONF_FILE" ]]; then
                CONF_FILE="$1"
            elif [[ -z "$AIR_DATE_ARG" ]]; then
                AIR_DATE_ARG="$1"
            else
                echo "Error: Unexpected positional argument: $1" >&2
                exit 2
            fi
            shift
            ;;
    esac
done

if [[ -n "$CONF_FILE" ]]; then
    if [[ ! -f "$CONF_FILE" ]]; then
        echo "Error: Config file not found: $CONF_FILE" >&2
        exit 2
    fi
    # shellcheck disable=SC1090
    source "$CONF_FILE"
fi

AIR_DATE="${AIR_DATE_ARG:-${AIR_DATE:-$(date +%Y-%m-%d)}}"

if ! python3 - "$AIR_DATE" <<'PY' >/dev/null 2>&1
import sys
from datetime import datetime
datetime.strptime(sys.argv[1], "%Y-%m-%d")
PY
then
    echo "Error: Invalid AIR_DATE '${AIR_DATE}' (expected YYYY-MM-DD)." >&2
    exit 2
fi

YEAR="${YEAR:-${AIR_DATE:0:4}}"

SHOW_NAME="${SHOW_NAME:-Radio Show}"
DJ_NAME="${DJ_NAME:-Host}"
STATION_NAME="${STATION_NAME:-Community Radio}"
GENRE="${GENRE:-Radio}"
STREAM_URL="${STREAM_URL:-}"
FEED_URL="${FEED_URL:-}"
ARCHIVE_PAGE_URL="${ARCHIVE_PAGE_URL:-}"
ARCHIVE_KEYWORDS="${ARCHIVE_KEYWORDS:-}"
RECORD_SECONDS="${RECORD_SECONDS:-7200}"
BITRATE="${BITRATE:-192k}"
MAX_RECONNECTS="${CLI_MAX_RECONNECTS:-${MAX_RECONNECTS:-20}}"
RECONNECT_DELAY="${CLI_RECONNECT_DELAY:-${RECONNECT_DELAY:-3}}"
MIN_SEGMENT_BYTES="${MIN_SEGMENT_BYTES:-1024}"
RW_TIMEOUT_US="${RW_TIMEOUT_US:-15000000}"
FFMPEG_BIN="${FFMPEG_BIN:-ffmpeg}"
FFPROBE_BIN="${FFPROBE_BIN:-ffprobe}"

for _pair in "RECORD_SECONDS:${RECORD_SECONDS}" "MAX_RECONNECTS:${MAX_RECONNECTS}" "RECONNECT_DELAY:${RECONNECT_DELAY}" "MIN_SEGMENT_BYTES:${MIN_SEGMENT_BYTES}" "RW_TIMEOUT_US:${RW_TIMEOUT_US}"; do
    _k="${_pair%%:*}"
    _v="${_pair#*:}"
    if [[ ! "$_v" =~ ^[0-9]+$ ]]; then
        echo "Error: ${_k} must be a non-negative integer (got '${_v}')." >&2
        exit 2
    fi
done
if (( RECORD_SECONDS <= 0 )); then
    echo "Error: RECORD_SECONDS must be greater than 0." >&2
    exit 2
fi

BASE_DIR="${LIBRARY_DIR:-$HOME/Music/Radio_Recordings}"
DEST_DIR="${BASE_DIR}/${SHOW_NAME}"
FULL_DIR="${DEST_DIR}/Full Broadcasts"
COVER_ART="${COVER_ART:-${DEST_DIR}/cover.jpg}"
OUTPUT_FILE="${FULL_DIR}/${SHOW_NAME} - ${AIR_DATE}.mp3"

PLEX_HOST="${PLEX_HOST:-}"
PLEX_SECTION_ID="${PLEX_SECTION_ID:-}"
PLEX_TOKEN="${PLEX_TOKEN:-}"

if (( DRY_RUN == 1 )); then
    if [[ "$MODE" == "--live" ]]; then
        RESOLVED_MODE="live"
    elif [[ -n "$FEED_URL" ]]; then
        RESOLVED_MODE="archive-streamguys"
    elif [[ -n "$ARCHIVE_PAGE_URL" ]]; then
        RESOLVED_MODE="archive-html"
    else
        RESOLVED_MODE="live"
    fi

    if (( JSON_OUTPUT == 1 )); then
        python3 - \
            "$VERSION" "$RESOLVED_MODE" "$AIR_DATE" "$SHOW_NAME" "$DJ_NAME" "$STATION_NAME" \
            "$GENRE" "$STREAM_URL" "$FEED_URL" "$ARCHIVE_PAGE_URL" "$RECORD_SECONDS" \
            "$BITRATE" "$MAX_RECONNECTS" "$RECONNECT_DELAY" "$OUTPUT_FILE" \
            "${SPLIT_PLAYLIST:-0}" "${SPINITRON_SHOW_ID:-}" "$NO_CUE" "$NO_M3U8" <<'PY'
import json, sys
(
    version, mode, air_date, show_name, dj_name, station,
    genre, stream_url, feed_url, archive_page_url, record_seconds,
    bitrate, max_reconnects, reconnect_delay, output_file,
    split_playlist, spinitron_show_id, no_cue, no_m3u8
) = sys.argv[1:]
print(json.dumps({
    "version": version,
    "dry_run": True,
    "mode": mode,
    "air_date": air_date,
    "show_name": show_name,
    "dj_name": dj_name,
    "station_name": station,
    "genre": genre,
    "stream_url": stream_url,
    "feed_url": feed_url,
    "archive_page_url": archive_page_url,
    "record_seconds": int(record_seconds),
    "bitrate": bitrate,
    "max_reconnects": int(max_reconnects),
    "reconnect_delay": int(reconnect_delay),
    "output_file": output_file,
    "split_playlist": split_playlist == "1",
    "spinitron_show_id": spinitron_show_id,
    "export_cue": no_cue != "1",
    "export_m3u8": no_m3u8 != "1",
}, indent=2))
PY
    else
        echo "[DRY-RUN] spinitron-radio-archiver v${VERSION}"
        echo "  Mode:           ${RESOLVED_MODE}"
        echo "  Air Date:       ${AIR_DATE}"
        echo "  Show:           ${SHOW_NAME} (${STATION_NAME} / ${DJ_NAME})"
        echo "  Record Seconds: ${RECORD_SECONDS}s (max reconnects=${MAX_RECONNECTS}, delay=${RECONNECT_DELAY}s)"
        echo "  Output File:    ${OUTPUT_FILE}"
        echo "  Split Playlist: ${SPLIT_PLAYLIST:-0} (cue=$([[ $NO_CUE -eq 1 ]] && echo no || echo yes), m3u8=$([[ $NO_M3U8 -eq 1 ]] && echo no || echo yes))"
    fi
    exit 0
fi

TEMP_DIR="$(mktemp -d /tmp/radio_rec_XXXXXX)"
trap 'rm -rf "$TEMP_DIR"' EXIT
RAW_FILE="${TEMP_DIR}/raw_${AIR_DATE}.mp3"

mkdir -p "${FULL_DIR}"

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"
}

probe_duration_seconds() {
    local target="$1"
    local raw_dur
    raw_dur="$("$FFPROBE_BIN" -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "$target" 2>/dev/null || true)"
    python3 - "$raw_dur" <<'PY'
import math, sys
try:
    v = float(sys.argv[1].strip())
    if math.isfinite(v) and v > 0:
        print(f"{v:.3f}")
    else:
        print("0.000")
except Exception:
    print("0.000")
PY
}

fetch_streamguys_json_archive() {
    python3 - "${FEED_URL}" "${AIR_DATE}" <<'PY'
import json, sys, urllib.request
feed_url, target_date = sys.argv[1], sys.argv[2]
req = urllib.request.Request(feed_url, headers={"User-Agent": "Mozilla/5.0"})
with urllib.request.urlopen(req, timeout=15) as resp:
    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
for b in data.get("recent_broadcasts", []):
    if b.get("sortableDate") == target_date and b.get("url"):
        print(b["url"])
        sys.exit(0)
sys.exit(1)
PY
}

fetch_html_data_stream_archive() {
    python3 - "${ARCHIVE_PAGE_URL}" "${AIR_DATE}" "${ARCHIVE_KEYWORDS}" <<'PY'
import re, sys, urllib.request
page_url, air_date, kw_csv = sys.argv[1], sys.argv[2].replace("-", ""), sys.argv[3]
keywords = [k.strip().lower() for k in kw_csv.split(",") if k.strip()]
req = urllib.request.Request(page_url, headers={"User-Agent": "Mozilla/5.0"})
with urllib.request.urlopen(req, timeout=15) as resp:
    html = resp.read().decode("utf-8", errors="ignore")
for s in re.findall(r'data-stream="([^"]+)"', html):
    if air_date in s and (not keywords or any(k in s.lower() for k in keywords)):
        print(s)
        sys.exit(0)
sys.exit(1)
PY
}

capture_live_resilient() {
    local start_epoch deadline now wall_rem audio_rem remaining
    local attempt=0 seg_idx=0 rc=0 seg_file seg_size seg_dur
    local captured_sec="0.000"
    local -a segments=()
    local -a input_opts=()

    if [[ "$STREAM_URL" =~ ^https?:// ]]; then
        input_opts=(
            -reconnect 1
            -reconnect_at_eof 1
            -reconnect_streamed 1
            -reconnect_on_network_error 1
            -reconnect_on_http_error 4xx,5xx
            -reconnect_delay_max 10
            -rw_timeout "${RW_TIMEOUT_US}"
        )
    fi

    start_epoch="$(date +%s)"
    deadline=$((start_epoch + RECORD_SECONDS))

    log "Capturing live stream (${STATION_NAME} - ${SHOW_NAME}) for ${RECORD_SECONDS}s (max reconnects=${MAX_RECONNECTS})..."

    while true; do
        now="$(date +%s)"
        wall_rem=$((deadline - now))
        audio_rem="$(python3 - "$RECORD_SECONDS" "$captured_sec" <<'PY'
import math, sys
target = float(sys.argv[1])
captured = float(sys.argv[2])
rem = target - captured
print(max(0, int(math.ceil(rem - 0.25))))
PY
)"
        if (( wall_rem <= 0 || audio_rem <= 0 )); then
            break
        fi
        remaining=$(( wall_rem < audio_rem ? wall_rem : audio_rem ))

        seg_idx=$((seg_idx + 1))
        seg_file="${TEMP_DIR}/seg_$(printf '%03d' "$seg_idx").mp3"

        rc=0
        "$FFMPEG_BIN" -y -nostdin -loglevel warning \
            "${input_opts[@]}" \
            -i "${STREAM_URL}" \
            -t "${remaining}" \
            -c:a libmp3lame -b:a "${BITRATE}" \
            "${seg_file}" || rc=$?

        if [[ -f "$seg_file" ]]; then
            seg_size="$(wc -c < "$seg_file" | tr -d ' ')"
            if (( seg_size >= MIN_SEGMENT_BYTES )); then
                seg_dur="$(probe_duration_seconds "$seg_file")"
                if python3 - "$seg_dur" <<'PY' >/dev/null 2>&1
import sys
sys.exit(0 if float(sys.argv[1]) > 0.0 else 1)
PY
                then
                    segments+=("$seg_file")
                    captured_sec="$(python3 - "$captured_sec" "$seg_dur" <<'PY'
import sys
print(f"{float(sys.argv[1]) + float(sys.argv[2]):.3f}")
PY
)"
                    log "Segment #${#segments[@]} captured (${seg_dur}s, ${seg_size} bytes, rc=${rc}, total=${captured_sec}s/${RECORD_SECONDS}s)."
                else
                    rm -f "$seg_file"
                    log "Discarded corrupt/zero-duration segment (${seg_size} bytes, dur=${seg_dur}s, rc=${rc})."
                fi
            else
                rm -f "$seg_file"
                log "Discarded tiny/empty segment (${seg_size} bytes, rc=${rc})."
            fi
        else
            log "Segment capture failed with no output (rc=${rc})."
        fi

        # Re-check whether target duration or wall deadline is already satisfied
        now="$(date +%s)"
        wall_rem=$((deadline - now))
        audio_rem="$(python3 - "$RECORD_SECONDS" "$captured_sec" <<'PY'
import math, sys
target = float(sys.argv[1])
captured = float(sys.argv[2])
rem = target - captured
print(max(0, int(math.ceil(rem - 0.25))))
PY
)"
        if (( wall_rem <= 0 || audio_rem <= 0 )); then
            break
        fi

        attempt=$((attempt + 1))
        if (( attempt > MAX_RECONNECTS )); then
            log "WARNING: Reached max reconnect attempts (${MAX_RECONNECTS}) with ${captured_sec}s captured."
            break
        fi

        local sleep_s="$RECONNECT_DELAY"
        if (( sleep_s > wall_rem )); then
            sleep_s="$wall_rem"
        fi
        log "Stream interrupted (rc=${rc}, remaining=${wall_rem}s wall / ${audio_rem}s audio). Reconnecting (${attempt}/${MAX_RECONNECTS}) in ${sleep_s}s..."
        if (( sleep_s > 0 )); then
            sleep "$sleep_s"
        fi
    done

    if (( ${#segments[@]} == 0 )); then
        echo "Error: Live stream capture failed — 0 valid audio segments captured after ${attempt} reconnect attempt(s)." >&2
        return 1
    elif (( ${#segments[@]} == 1 )); then
        mv "${segments[0]}" "${RAW_FILE}"
        log "Single continuous segment saved (${captured_sec}s)."
    else
        local concat_list="${TEMP_DIR}/concat_list.txt"
        : > "$concat_list"
        for s in "${segments[@]}"; do
            printf "file '%s'\n" "${s//\'/\'\\\'\'}" >> "$concat_list"
        done
        log "Concatenating ${#segments[@]} recovered stream segments losslessly..."
        "$FFMPEG_BIN" -y -nostdin -loglevel warning \
            -f concat -safe 0 -i "$concat_list" \
            -c copy "${RAW_FILE}"
        log "Concatenated ${#segments[@]} segments into continuous broadcast (${captured_sec}s)."
    fi
}

ARCHIVE_URL=""
if [[ "$MODE" != "--live" ]]; then
    if [[ -n "$FEED_URL" ]]; then
        ARCHIVE_URL="$(fetch_streamguys_json_archive 2>/dev/null || true)"
    elif [[ -n "$ARCHIVE_PAGE_URL" ]]; then
        ARCHIVE_URL="$(fetch_html_data_stream_archive 2>/dev/null || true)"
    fi
fi

if [[ -n "$ARCHIVE_URL" ]]; then
    log "Downloading on-demand archive: ${ARCHIVE_URL}"
    curl -fsSL "${ARCHIVE_URL}" -o "${RAW_FILE}"
elif [[ "$MODE" == "--live" || ( -z "$FEED_URL" && -z "$ARCHIVE_PAGE_URL" ) ]]; then
    [[ -n "$STREAM_URL" ]] || { echo "STREAM_URL is required for live recording." >&2; exit 1; }
    capture_live_resilient
else
    log "No on-demand archive published yet for ${AIR_DATE}; rerun with --live during airtime."
    exit 0
fi

log "Tagging ID3v2.3 metadata -> ${OUTPUT_FILE}"
COMMON_META=(
    -id3v2_version 3
    -metadata "artist=${SHOW_NAME}"
    -metadata "album_artist=${SHOW_NAME}"
    -metadata "album=${SHOW_NAME} (${YEAR})"
    -metadata "title=${SHOW_NAME} - ${AIR_DATE}"
    -metadata "date=${AIR_DATE}"
    -metadata "year=${YEAR}"
    -metadata "publisher=${STATION_NAME}"
    -metadata "genre=${GENRE}"
    -metadata "comment=Recorded from ${STATION_NAME} - ${SHOW_NAME} (${DJ_NAME})."
)

TAGGED_TMP="${FULL_DIR}/.${SHOW_NAME} - ${AIR_DATE}.mp3.tmp.$$"
if [[ -f "${COVER_ART}" ]]; then
    "$FFMPEG_BIN" -y -nostdin -loglevel warning -i "${RAW_FILE}" -i "${COVER_ART}" \
        -map 0:a -map 1:v -c:a copy -c:v copy \
        -metadata:s:v title="Album cover" -metadata:s:v comment="Cover (front)" \
        "${COMMON_META[@]}" -f mp3 "${TAGGED_TMP}"
else
    "$FFMPEG_BIN" -y -nostdin -loglevel warning -i "${RAW_FILE}" -c copy "${COMMON_META[@]}" -f mp3 "${TAGGED_TMP}"
fi
mv -f "${TAGGED_TMP}" "${OUTPUT_FILE}"

if [[ "${SPLIT_PLAYLIST:-0}" == "1" && -n "${SPINITRON_SHOW_ID:-}" ]]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    SPLITTER_PY="${SCRIPT_DIR}/split_broadcast.py"
    if [[ -f "$SPLITTER_PY" ]]; then
        EXTRA_ARGS=()
        [[ -n "${SPINITRON_URL_TEMPLATE:-}" ]] && EXTRA_ARGS+=(--spinitron-url-template "${SPINITRON_URL_TEMPLATE}")
        [[ -n "${START_TIME:-}" ]] && EXTRA_ARGS+=(--start-time "${START_TIME}")
        [[ -n "${TZ_OFFSET:-}" ]] && EXTRA_ARGS+=(--tz-offset "${TZ_OFFSET}")
        [[ -n "${GENRE:-}" ]] && EXTRA_ARGS+=(--genre "${GENRE}")
        (( NO_CUE == 1 )) && EXTRA_ARGS+=(--no-cue)
        (( NO_M3U8 == 1 )) && EXTRA_ARGS+=(--no-m3u8)
        python3 "$SPLITTER_PY" \
            --input "${OUTPUT_FILE}" \
            --date "${AIR_DATE}" \
            --show-name "${SHOW_NAME}" \
            --station "${STATION_NAME}" \
            --artist "${DJ_NAME}" \
            --show-id "${SPINITRON_SHOW_ID}" \
            --output-dir "${DEST_DIR}/${AIR_DATE}" \
            "${EXTRA_ARGS[@]}"
    fi
fi

if [[ -n "$PLEX_HOST" && -n "$PLEX_SECTION_ID" ]]; then
    PLEX_CURL_ARGS=(-fsS -X GET)
    [[ -n "$PLEX_TOKEN" ]] && PLEX_CURL_ARGS+=(-H "X-Plex-Token: ${PLEX_TOKEN}")
    curl "${PLEX_CURL_ARGS[@]}" "http://${PLEX_HOST}:32400/library/sections/${PLEX_SECTION_ID}/refresh" >/dev/null 2>&1 || true
    log "Triggered Plex section ${PLEX_SECTION_ID} refresh on ${PLEX_HOST}."
fi

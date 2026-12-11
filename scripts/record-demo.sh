#!/usr/bin/env bash
# Records the demo for the README: the web UI in Chromium, uploading the sample
# data and answering a question, with every step the agent takes. It writes:
#   artifacts/demo/demo.gif   the GIF for the README (docs/demo.gif)
#   artifacts/demo/demo.mp4   the same as a video, sharper, to share elsewhere
#   artifacts/demo/answer.md  the question, the answer, and how long it took
#
# With the real model, it needs your API key, in .env or in ANTHROPIC_API_KEY,
# and spends the tokens of one question (of two, if the first try fails):
#   make demo
# A dry run, with the fake API of the browser tests, needs no key and costs
# nothing. CI runs it on every pull request:
#   scripts/record-demo.sh --fake
#
# It needs the backend's packages (make setup), the web UI's packages and a
# fresh build (make web-setup, then npm run build in frontend/; make demo
# builds), Playwright's Chromium (npx playwright install chromium) and ffmpeg.
# DEMO_QUESTION asks another question. LEARNING.md (Lesson 5, part 4) explains
# how it works.
set -euo pipefail

# Work from the repository root, wherever the script was started from.
cd "$(dirname "$0")/.."

out="artifacts/demo"
# A port of its own for the API, so the demo never meets `make run` (port 8000).
api_port=8300
# The largest GIF, in kB, that may go into the repository as docs/demo.gif.
# .pre-commit-config.yaml checks the same limit.
max_kb=3072

fail() {
  echo "Recording the demo FAILED: $*" >&2
  exit 1
}

case "${1:-}" in
  "") fake=false ;;
  --fake) fake=true ;;
  *)
    echo "Usage: scripts/record-demo.sh [--fake]" >&2
    exit 2
    ;;
esac

command -v ffmpeg >/dev/null ||
  fail "ffmpeg is not installed (Ubuntu: sudo apt-get install ffmpeg; macOS: brew install ffmpeg)"
[ -f frontend/.next/standalone/server.js ] ||
  fail "build the web UI first: npm --prefix frontend run build"

mkdir -p "$out"
rm -f "$out/demo.gif" "$out/demo.mp4" "$out/answer.md" "$out/frames.txt" "$out/api.log"

api_pid=""
# This runs when the script ends, whether it passed or failed: it stops the
# API, and after a failure it prints the end of the API's log.
cleanup() {
  local status=$?
  if [ -n "$api_pid" ]; then
    kill "$api_pid" 2>/dev/null || true
    wait "$api_pid" 2>/dev/null || true
  fi
  if [ "$status" -ne 0 ] && [ -f "$out/api.log" ]; then
    echo "--- The end of the API's log ---" >&2
    tail -n 40 "$out/api.log" >&2
  fi
}
trap cleanup EXIT

if [ "$fake" = false ]; then
  # Another program on the port would answer in place of our API.
  if curl --silent --max-time 2 "http://127.0.0.1:$api_port/" >/dev/null; then
    fail "port $api_port is in use: stop the program that uses it"
  fi
  echo "Starting the API on port $api_port"
  # A new, empty database in memory: the demo uploads the sample data itself.
  # Settings in the environment win over .env, so the recording never shows
  # your own datasets, nor the tables of your own Postgres database.
  (
    cd backend
    DUCKDB_PATH=":memory:" POSTGRES_URL="" exec uv run uvicorn app.main:app \
      --host 127.0.0.1 --port "$api_port"
  ) >"$out/api.log" 2>&1 &
  api_pid=$!
  # Only the API needs the key. The web UI and the browser start without it.
  unset ANTHROPIC_API_KEY GEMINI_API_KEY
  for _ in $(seq 1 60); do
    if curl --silent --fail "http://127.0.0.1:$api_port/health" >/dev/null; then
      break
    fi
    kill -0 "$api_pid" 2>/dev/null || fail "the API stopped"
    sleep 1
  done
  curl --silent --fail "http://127.0.0.1:$api_port/health" >/dev/null ||
    fail "the API did not start within 60 seconds"
  export DEMO_API_URL="http://127.0.0.1:$api_port"
fi

echo "Recording (frontend/demo/demo.spec.ts)"
DEMO_OUTPUT="$PWD/$out" npm --prefix frontend run demo
[ -f "$out/frames.txt" ] || fail "the recording wrote no frames"

# A GIF has at most 256 colors in each frame. ffmpeg makes it in two passes
# over the frames: palettegen picks the best 256 colors, then paletteuse maps
# each frame to them. diff_mode=rectangle stores only the part of a frame that
# changed. The first setting that fits in max_kb wins.
echo "Making the GIF (at most $max_kb kB)"
size_kb=0
for setting in "1024 10" "960 8" "800 8" "800 6"; do
  read -r width fps <<<"$setting"
  ffmpeg -loglevel error -y -f concat -i "$out/frames.txt" -vf \
    "fps=$fps,scale=$width:-2:flags=lanczos,split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle" \
    -loop 0 "$out/demo.gif"
  size_kb=$(($(wc -c <"$out/demo.gif") / 1024))
  echo "  $width pixels wide, $fps frames a second: $size_kb kB"
  if [ "$size_kb" -le "$max_kb" ]; then
    break
  fi
done
[ "$size_kb" -le "$max_kb" ] || fail "even the smallest GIF is larger than $max_kb kB"

# H.264 in an MP4 file plays everywhere. yuv420p is the pixel format that every
# player supports, and +faststart lets a browser start playing it at once.
echo "Making the video"
ffmpeg -loglevel error -y -f concat -i "$out/frames.txt" \
  -vf "fps=30,format=yuv420p" -c:v libx264 -crf 20 -preset slow -movflags +faststart \
  "$out/demo.mp4"

echo "Done: $out/demo.gif ($size_kb kB), $out/demo.mp4 and $out/answer.md"

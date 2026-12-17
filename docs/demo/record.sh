#!/bin/sh
# Re-record docs/demo/demo.gif. Needs the .venv from the README, uv, ffmpeg and Google Chrome,
# which runs without a window and without your profile. --ask also needs Claude Code, signed in: it asks the
# questions again and replaces chat.json.
set -eu
cd "$(dirname "$0")/../.."
uv run --no-project --with playwright==1.66.0 --with httpx==0.29.0 python docs/demo/record.py "$@"
ls -lh docs/demo/demo.gif

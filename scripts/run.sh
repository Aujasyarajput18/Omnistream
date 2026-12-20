#!/usr/bin/env bash
#
# OmniStream — Quick Start
# Run from anywhere in the repo:  ./scripts/run.sh [options]
#
# Options are passed directly to `python -m omnistream`, e.g.:
#   ./scripts/run.sh --play /path/to/song.mp3
#   ./scripts/run.sh --port 9000 --play song.mp3
#   ./scripts/run.sh -v     (verbose logging)
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVER_DIR="$REPO_ROOT/server"
VENV_DIR="$SERVER_DIR/.venv"

# ── Check setup has been run ────────────────────────────────────────────────
if [ ! -d "$VENV_DIR" ]; then
    echo ""
    echo "  ✗ Virtual environment not found."
    echo "  Run setup first:"
    echo "    chmod +x scripts/setup.sh && ./scripts/setup.sh"
    echo ""
    exit 1
fi

# A moved/renamed repo leaves a venv whose scripts point at the old path.
if [ ! -x "$(head -1 "$VENV_DIR/bin/pip" 2>/dev/null | sed 's/^#!//')" ]; then
    echo ""
    echo "  ✗ Virtual environment is broken (the folder was probably moved)."
    echo "  Re-run setup to rebuild it:"
    echo "    ./scripts/setup.sh"
    echo ""
    exit 1
fi

# ── Activate venv ───────────────────────────────────────────────────────────
source "$VENV_DIR/bin/activate"

# ── Check FFmpeg ────────────────────────────────────────────────────────────
if ! command -v ffmpeg &> /dev/null; then
    echo ""
    echo "  ⚠  FFmpeg not found — audio streaming won't work."
    echo "     Install it:"
    echo "       macOS:   brew install ffmpeg"
    echo "       Ubuntu:  sudo apt install ffmpeg"
    echo "       Windows: choco install ffmpeg"
    echo ""
fi

# ── Print local addresses ───────────────────────────────────────────────────
LOCAL_IP=$(python3 -c "
import sys
from pathlib import Path
sys.path.insert(0, str(Path('$SERVER_DIR')))
try:
    from omnistream.config import settings
    print(settings.local_ip_formatted)
except Exception:
    print('localhost')
" 2>/dev/null || echo "localhost")

BONJOUR_HOST=$(python3 -c "
import socket
h = socket.gethostname()
# Ensure it ends in .local
if not h.endswith('.local'):
    h = h + '.local'
print(h)
" 2>/dev/null || hostname)

# OMNI_PORT is the server's documented Pydantic setting.  Keep the older
# OMNISTREAM_PORT spelling as a compatibility fallback.
PORT="${OMNI_PORT:-${OMNISTREAM_PORT:-8000}}"
# Parse --port from args if provided
for i in "$@"; do
    if [[ "$i" == "--port="* ]]; then
        PORT="${i#*=}"
    fi
done
# Check next arg after --port
prev=""
for i in "$@"; do
    if [[ "$prev" == "--port" ]]; then PORT="$i"; fi
    prev="$i"
done

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  🎧 OmniStream"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""
echo "  → Web UI (this device):   http://localhost:$PORT"
echo "  → Web UI (other devices): http://$BONJOUR_HOST:$PORT  ← share this!"
echo ""
echo "  📱 Tell friends to open this in their browser:"
echo "     http://$BONJOUR_HOST:$PORT"
echo ""
echo "  (Fallback IP if .local fails: http://$LOCAL_IP:$PORT)"
echo ""
echo "  Press Ctrl+C to stop."
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

# ── macOS: Check network binding permission ─────────────────────────────────
if [[ "$(uname -s)" == "Darwin" ]]; then
    CAN_BIND=$(python -c "
import socket
try:
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    s.close()
    print('yes')
except PermissionError:
    print('no')
except Exception:
    print('yes')
" 2>/dev/null || echo "unknown")

    if [ "$CAN_BIND" = "no" ]; then
        echo ""
        echo "  ⚠  Cannot bind sockets from this terminal environment."
        echo "     (macOS Sequoia sandboxes IDE terminals — network binding is blocked)"
        echo ""
        echo "  ✅  Fix: Open the macOS Terminal.app and run:"
        echo "       cd $(pwd)"
        echo "       ./scripts/run.sh --no-tunnel"
        echo ""
        echo "  Or run the permission fix script once:"
        echo "       ./scripts/fix-macos-network.sh"
        echo ""
        exit 1
    fi
fi

# ── Run the server ──────────────────────────────────────────────────────────
cd "$SERVER_DIR"
exec python -m omnistream "$@"

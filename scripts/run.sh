#!/usr/bin/env bash
#
# OmniStream — Quick Start
# Run from anywhere in the repo:  ./scripts/run.sh [options]
#
# Options are passed directly to `omnistream`, e.g.:
#   ./scripts/run.sh --play /path/to/song.mp3
#   ./scripts/run.sh --port 9000 --play song.mp3
#   ./scripts/run.sh -v     (verbose logging)
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="$REPO_ROOT/.venv"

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
        echo "       ./scripts/run.sh"
        echo ""
        echo "  Or run the permission fix script once:"
        echo "       ./scripts/fix-macos-network.sh"
        echo ""
        exit 1
    fi
fi

# ── Run the server ──────────────────────────────────────────────────────────
exec python -m omnistream "$@"

#!/usr/bin/env bash
#
# OmniStream — Development Setup
# Run this once to work on OmniStream itself. To just use it:
#   pip install omnistream-audio
#
set -euo pipefail

echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  OmniStream Setup"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# Check Python version
PYTHON=${PYTHON:-python3}
echo ""
echo "→ Checking Python..."
$PYTHON --version

PY_VERSION=$($PYTHON -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
PY_MAJOR=$($PYTHON -c "import sys; print(sys.version_info.major)")
PY_MINOR=$($PYTHON -c "import sys; print(sys.version_info.minor)")

if [ "$PY_MAJOR" -lt 3 ] || ([ "$PY_MAJOR" -eq 3 ] && [ "$PY_MINOR" -lt 11 ]); then
    echo "✗ Python 3.11+ required, got $PY_VERSION"
    exit 1
fi
echo "  ✓ Python $PY_VERSION"

# Check FFmpeg
echo ""
echo "→ Checking FFmpeg..."
if command -v ffmpeg &> /dev/null; then
    FFMPEG_VERSION=$(ffmpeg -version 2>&1 | head -1)
    echo "  ✓ $FFMPEG_VERSION"
else
    echo "  ✗ FFmpeg not found!"
    echo ""
    echo "  Install FFmpeg:"
    echo "    macOS:   brew install ffmpeg"
    echo "    Ubuntu:  sudo apt install ffmpeg"
    echo "    Windows: choco install ffmpeg"
    echo ""
    echo "  Continuing without FFmpeg (streaming won't work until installed)..."
fi

# Create virtual environment
echo ""
echo "→ Setting up Python virtual environment..."
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

# A venv hard-codes its own path. If the repo folder was moved or renamed,
# the old .venv is broken (pip fails with "bad interpreter"), so rebuild it.
if [ -d ".venv" ] && [ ! -x "$(head -1 .venv/bin/pip 2>/dev/null | sed 's/^#!//')" ]; then
    echo "  ⚠  Existing .venv is broken (was the folder moved?) — recreating it"
    rm -rf .venv
fi

if [ ! -d ".venv" ]; then
    $PYTHON -m venv .venv
    echo "  ✓ Created .venv"
else
    echo "  ✓ .venv already exists"
fi

# Activate and install
source .venv/bin/activate
echo ""
echo "→ Installing Python dependencies..."
pip install -e ".[dev]" --quiet
echo "  ✓ Dependencies installed"

# ── macOS: Fix network permissions for Python (macOS 14+ / Sequoia) ───────────
if [[ "$(uname -s)" == "Darwin" ]]; then
    echo ""
    echo "→ Checking macOS network permissions for Python..."

    PYTHON_BIN="$(readlink -f .venv/bin/python 2>/dev/null || realpath .venv/bin/python 2>/dev/null || .venv/bin/python -c 'import sys; print(sys.executable)')"

    # Test if we can bind a socket
    CAN_BIND=$(.venv/bin/python -c "
import socket, sys
try:
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    s.close()
    print('yes')
except PermissionError:
    print('no')
except Exception:
    print('yes')
" 2>/dev/null || echo "no")

    if [ "$CAN_BIND" = "no" ]; then
        echo "  ⚠  Python cannot bind sockets (macOS Sequoia network sandbox)."
        echo "  → Re-signing Python binary with network entitlements..."

        # Create entitlements plist
        ENTS_FILE="$(pwd)/network_entitlements.plist"
        cat > "$ENTS_FILE" << 'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>com.apple.security.network.server</key>
    <true/>
    <key>com.apple.security.network.client</key>
    <true/>
    <key>com.apple.security.cs.allow-jit</key>
    <true/>
    <key>com.apple.security.cs.allow-unsigned-executable-memory</key>
    <true/>
    <key>com.apple.security.cs.disable-library-validation</key>
    <true/>
    <key>com.apple.security.automation.apple-events</key>
    <true/>
    <key>com.apple.security.get-task-allow</key>
    <true/>
</dict>
</plist>
PLIST

        # Attempt ad-hoc re-sign
        if codesign --force --sign - --entitlements "$ENTS_FILE" --timestamp=none "$PYTHON_BIN" 2>/dev/null; then
            echo "  ✓ Python re-signed with network entitlements"
        else
            echo "  ⚠  Could not auto-fix. You may need to run from Terminal.app."
            echo "     Or try: codesign --force --sign - --entitlements $ENTS_FILE $PYTHON_BIN"
        fi
    else
        echo "  ✓ Python network permissions OK"
    fi
fi

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  ✓ Setup complete!"
echo ""
echo "  Start the server:"
echo "    ./scripts/run.sh"
echo ""
echo "  Or manually:"
echo "    source .venv/bin/activate"
echo "    omnistream"
echo ""
echo "  Start with a file already playing:"
echo "    ./scripts/run.sh --play path/to/song.mp3"
echo ""
echo "  Run the tests:"
echo "    source .venv/bin/activate && pytest"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

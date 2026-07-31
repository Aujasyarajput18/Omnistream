#!/usr/bin/env bash
#
# OmniStream — macOS Network Permission Fix
#
# On macOS 14+ (Sequoia/newer), Python binaries need the network.server
# entitlement to bind TCP sockets. This script re-signs the venv Python
# with the correct entitlements so the server can start.
#
# Run this once after setup.sh if you get "Operation not permitted" on startup.
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SERVER_DIR="$REPO_ROOT/server"
VENV_DIR="$SERVER_DIR/.venv"
ENTS_FILE="$SERVER_DIR/network_entitlements.plist"

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  OmniStream — macOS Network Permission Fix"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "  This script is only needed on macOS."
    exit 0
fi

if [ ! -d "$VENV_DIR" ]; then
    echo "  ✗ Virtual environment not found. Run setup.sh first."
    exit 1
fi

# Resolve the actual python binary (not a symlink)
PYTHON_BIN="$("$VENV_DIR/bin/python" -c 'import sys; print(sys.executable)')"
echo "  Python binary: $PYTHON_BIN"

# Test if socket binding already works
CAN_BIND=$("$VENV_DIR/bin/python" -c "
import socket
try:
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    s.close()
    print('yes')
except PermissionError:
    print('no')
except Exception as e:
    print('yes')  # different error, not a permission issue
" 2>/dev/null || echo "unknown")

if [ "$CAN_BIND" = "yes" ]; then
    echo "  ✓ Python can already bind sockets — no fix needed."
    exit 0
fi

echo "  ⚠  Python cannot bind sockets (macOS Sequoia network sandbox)"
echo ""
echo "  → Re-signing Python with network entitlements..."
echo ""

# Write the entitlements plist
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

echo "  Entitlements file: $ENTS_FILE"
echo ""

# Try ad-hoc signing
if codesign --force --sign - --entitlements "$ENTS_FILE" --timestamp=none "$PYTHON_BIN" 2>&1; then
    echo ""
    echo "  → Verifying..."
    CAN_BIND_AFTER=$("$VENV_DIR/bin/python" -c "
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

    if [ "$CAN_BIND_AFTER" = "yes" ]; then
        echo "  ✓ Fix successful! Python can now bind sockets."
    else
        echo "  ⚠  Signing succeeded but socket binding still fails."
        echo "     This may be a deeper system policy restriction."
        echo ""
        echo "  Alternative options:"
        echo "    1. Run the server from Terminal.app (not from the IDE)"
        echo "    2. Disable App Sandbox in System Settings → Privacy"
        echo "    3. Use a Docker container for the server"
    fi
else
    echo ""
    echo "  ✗ Could not sign Python binary."
    echo "    The binary may be in a system-protected location."
    echo ""
    echo "  Manual fix options:"
    echo "    1. Run from Terminal.app directly (may inherit different permissions)"
    echo "    2. Copy the Python binary to a local path, sign it, then use that copy:"
    echo "       cp $PYTHON_BIN $SERVER_DIR/python-omnistream"
    echo "       codesign --force --sign - --entitlements $ENTS_FILE $SERVER_DIR/python-omnistream"
    echo "       $SERVER_DIR/python-omnistream -m omnistream --no-tunnel"
fi

echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

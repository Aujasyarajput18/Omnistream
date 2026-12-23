"""Cloudflare Tunnel integration for internet-wide room sharing.

Launches `cloudflared tunnel --url http://localhost:<port>` as a background
subprocess and parses the public HTTPS URL from its output.  The URL is
stored in `settings.public_url` so the QR code, share links, and health
endpoint can all expose it.

If `cloudflared` is not installed, a helpful install hint is printed and
the server continues operating in LAN-only mode — no crash, no drama.

Install cloudflared:
    macOS:  brew install cloudflared
    Linux:  https://pkg.cloudflare.com/index.html
    Manual: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time

logger = logging.getLogger(__name__)

# Regex that matches the trycloudflare.com URL in cloudflared's stderr output
# Example line: "2024-01-01T00:00:00Z INF | https://omni-abc123.trycloudflare.com |"
_URL_PATTERN = re.compile(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com")

# How long to wait for cloudflared to print its URL before giving up
_STARTUP_TIMEOUT_S = 30

_background: set[asyncio.Task[None]] = set()


async def start_tunnel(port: int) -> str | None:
    """Start a Cloudflare Tunnel and return the public HTTPS URL.

    Launches cloudflared as a background process and reads its output until
    a trycloudflare.com URL appears.  The process is kept alive for the
    lifetime of the server — asyncio.CancelledError will propagate naturally
    when the server shuts down.

    Args:
        port: The local port the OmniStream server is listening on.

    Returns:
        The public URL (e.g. "https://omni-abc123.trycloudflare.com") or
        None if cloudflared is not installed or the URL couldn't be found.
    """
    cloudflared = shutil.which("cloudflared")
    if cloudflared is None:
        logger.warning(
            "cloudflared not found — running in LAN-only mode.\n"
            "  To enable internet sharing, install cloudflared:\n"
            "    macOS:  brew install cloudflared\n"
            "    Linux:  https://pkg.cloudflare.com/index.html\n"
            "  Then restart OmniStream."
        )
        return None

    cmd = [
        cloudflared,
        "tunnel",
        "--url", f"http://localhost:{port}",
        "--no-autoupdate",
    ]

    logger.info("Starting Cloudflare Tunnel → http://localhost:%d", port)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as e:
        logger.error("Failed to start cloudflared: %s", e)
        return None

    # cloudflared prints its URL to stderr (not stdout)
    public_url: str | None = None
    deadline = time.monotonic() + _STARTUP_TIMEOUT_S

    # Read stderr line by line until we spot the URL or hit the timeout
    if proc.stderr:
        while time.monotonic() < deadline:
            try:
                line_bytes = await asyncio.wait_for(
                    proc.stderr.readline(),
                    timeout=max(0.1, deadline - time.monotonic()),
                )
            except TimeoutError:
                break

            if not line_bytes:
                break

            line = line_bytes.decode("utf-8", errors="replace").strip()
            if line:
                logger.debug("[cloudflared] %s", line)

            match = _URL_PATTERN.search(line)
            if match:
                public_url = match.group(0)
                break

    if public_url:
        logger.info("Cloudflare Tunnel ready: %s", public_url)
        # Keep draining stderr in the background so the pipe doesn't block. This
        # task also stops cloudflared when the server exits, so keep hold of it:
        # asyncio only keeps a weak reference.
        _background.add(asyncio.create_task(_drain_stderr(proc)))
    else:
        logger.warning(
            "Cloudflare Tunnel started but public URL not found within %ds. "
            "Running in LAN-only mode.",
            _STARTUP_TIMEOUT_S,
        )
        proc.terminate()

    return public_url


async def _drain_stderr(proc: asyncio.subprocess.Process) -> None:
    """Drain cloudflared stderr in the background to prevent pipe blocking."""
    if proc.stderr is None:
        return
    try:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            logger.debug("[cloudflared] %s", line.decode("utf-8", errors="replace").rstrip())
    except asyncio.CancelledError:
        proc.terminate()
        raise
    except Exception:
        pass

"""OmniStream server entry point.

Usage:
    python -m omnistream                     # Start with defaults + Cloudflare Tunnel
    python -m omnistream --no-tunnel         # LAN-only mode (no tunnel)
    python -m omnistream --port 9000         # Custom port
    python -m omnistream --play song.mp3     # Start and immediately stream a file
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

import uvicorn

from omnistream import __version__
from omnistream.config import settings


def setup_logging(verbose: bool = False) -> None:
    """Configure logging with a clean format."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s │ %(levelname)-7s │ %(name)-25s │ %(message)s",
        datefmt="%H:%M:%S",
    )
    # Quiet noisy loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="omnistream",
        description="OmniStream — Self-hosted audio streaming platform",
    )
    parser.add_argument(
        "--version", action="version", version=f"OmniStream v{__version__}",
    )
    parser.add_argument(
        "--host", default=settings.host,
        help=f"Bind address (default: {settings.host})",
    )
    parser.add_argument(
        "--port", type=int, default=settings.port,
        help=f"HTTP port (default: {settings.port})",
    )
    parser.add_argument(
        "--play", metavar="FILE",
        help="Immediately start streaming this audio file",
    )
    parser.add_argument(
        "--no-tunnel", action="store_true",
        help="Disable Cloudflare Tunnel — LAN-only mode",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable debug logging",
    )
    return parser.parse_args()


async def _run(args: argparse.Namespace) -> None:
    """Async entry point — runs uvicorn and the Cloudflare Tunnel in parallel."""
    logger = logging.getLogger("omnistream")

    # Apply settings from args
    settings.host = args.host
    settings.port = args.port
    settings.enable_tunnel = not args.no_tunnel

    # On IPv6-only networks (common with mobile hotspots), an IPv4-only
    # 0.0.0.0 listener cannot be reached by other devices.  Prefer a dual-stack
    # IPv6 listener when the detected LAN address is IPv6, while preserving an
    # explicitly supplied host value.
    if args.host == "0.0.0.0" and ":" in settings.local_ip:
        settings.host = "::"

    # Build an explicit dual-stack socket when listening on IPv6.  macOS keeps
    # IPv6-only enabled by default, so a normal ``host='::'`` Uvicorn listener
    # does not accept IPv4 peers even when both devices are on the same LAN.
    listen_sockets = None
    if args.host in ("::", "0.0.0.0"):
        import socket
        if settings.host == "::":
            socket_v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            try:
                socket_v6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                socket_v6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                socket_v6.bind(("::", settings.port))
                socket_v6.listen(socket.SOMAXCONN)
                socket_v6.setblocking(False)
                listen_sockets = [socket_v6]
            except OSError:
                socket_v6.close()
                logger.warning("Dual-stack bind failed. Falling back to '0.0.0.0'.")
                settings.host = "0.0.0.0"

    # If --play is given, set env var so the lifespan handler picks it up
    if args.play:
        os.environ["OMNI_AUTOPLAY"] = args.play

    # ── Start Cloudflare Tunnel (unless disabled) ─────────────────────────
    if settings.enable_tunnel:
        from omnistream.utils.tunnel import start_tunnel
        public_url = await start_tunnel(settings.port)
        if public_url:
            settings.public_url = public_url
    else:
        logger.info("Tunnel disabled (--no-tunnel). Running in LAN-only mode.")

    # ── Print startup banner ──────────────────────────────────────────────
    logger.info("=" * 60)
    logger.info("  OmniStream v%s", __version__)
    logger.info("  Self-hosted audio streaming — fork it, own it")
    host_fmt = f"[{settings.host}]" if ":" in settings.host and not settings.host.startswith("[") else settings.host
    logger.info("  LAN:          http://%s:%d", settings.local_ip_formatted, settings.port)
    logger.info("  WebSocket:    ws://%s:%d/ws/audio", settings.local_ip_formatted, settings.port)
    logger.info("  Health:       http://%s:%d/api/health", settings.local_ip_formatted, settings.port)
    if settings.public_url:
        logger.info("  🌍 Internet:  %s", settings.public_url)
        logger.info("  Share link:   %s/?room=<code>", settings.public_url)
    else:
        logger.info("  Internet:     LAN-only (install cloudflared to enable)")
    logger.info("=" * 60)
    if args.play:
        logger.info("  Auto-play: %s", args.play)

    # ── Run uvicorn ───────────────────────────────────────────────────────
    config = uvicorn.Config(
        "omnistream.api.app:create_app",
        host=settings.host,
        port=settings.port,
        factory=True,
        log_level="warning",
        ws_ping_interval=20,
        ws_ping_timeout=20,
    )
    server = uvicorn.Server(config)
    if listen_sockets:
        # Uvicorn accepts a pre-bound socket and closes it during shutdown.
        await server.serve(sockets=listen_sockets)
    else:
        await server.serve()


def main() -> None:
    """Main entry point."""
    args = parse_args()
    setup_logging(args.verbose)
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

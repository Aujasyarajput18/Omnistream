"""OmniStream server entry point.

Usage:
    omnistream                     # Start for the local network
    omnistream --port 9000         # Custom port
    omnistream --play song.mp3     # Start and immediately stream a file
    omnistream --tunnel            # Also share over the internet (Cloudflare Tunnel)

``python -m omnistream`` does the same.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import io
import logging
import os
import shutil
import signal
import socket
import sys
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from omnistream import __version__

try:
    from omnistream.config import settings
    from omnistream.core.audio_capture import FFMPEG_HELP, URL_SCHEMES
except ValidationError as e:
    sys.exit("\n".join(
        f"omnistream: OMNI_{'_'.join(map(str, problem['loc'])).upper()}: {problem['msg']}"
        for problem in e.errors()
    ))

_EVERY_ADDRESS = ("0.0.0.0", "::")


class StartupError(Exception):
    """Something the user can fix, shown without a traceback."""


def setup_logging(verbose: bool = False) -> None:
    """Configure logging with a clean format."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            # Windows can't write characters like "│" and "→" to a file or pipe,
            # and would print a traceback for every log line instead.
            stream.reconfigure(errors="replace")
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s │ %(levelname)-7s │ %(name)-25s │ %(message)s",
        datefmt="%H:%M:%S",
    )
    # Quiet noisy loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        prog="omnistream",
        description="Play this computer's audio on everyone's phone, in sync, over Wi-Fi.",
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
        "--tunnel", action=argparse.BooleanOptionalAction, default=settings.enable_tunnel,
        help="Also share over the internet through a Cloudflare Tunnel (needs cloudflared)",
    )
    parser.add_argument(
        "--anyone-can-host", action="store_true", default=settings.anyone_can_host,
        help="Let any device on the network host rooms and choose what plays, "
             "not just this computer",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args(argv)
    if not 0 < args.port < 65536:
        parser.error("--port must be between 1 and 65535")
    if args.play and args.play.lower() != "system" and not args.play.startswith(URL_SCHEMES) \
            and not Path(args.play).is_file():
        parser.error(f"no such file: {args.play}")
    return args


def _listen(host: str, port: int) -> socket.socket:
    """Open the server's socket, or explain why it can't be opened."""
    in_use = StartupError(
        f"Port {port} is already in use, maybe by another OmniStream. "
        f"Close that program, or pick another port:  omnistream --port {port + 1}"
    )
    # macOS lets us share a port with a program that only listens on localhost.
    # This computer's browser would then open that program instead of OmniStream.
    if host in _EVERY_ADDRESS or settings.local_only:
        with contextlib.suppress(OSError), \
                socket.create_connection(("127.0.0.1", port), timeout=0.3):
            raise in_use

    is_ipv6 = ":" in host
    sock = socket.socket(socket.AF_INET6 if is_ipv6 else socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "posix":
            # Allow restarting right away. On Windows this option means something
            # else: it would let two programs use the same port.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if is_ipv6:
            # macOS keeps IPv6 sockets IPv6-only by default, so "::" would not
            # accept IPv4 devices on the same network.
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind((host, port))
        sock.listen(socket.SOMAXCONN)
        sock.setblocking(False)
    except OSError as e:
        sock.close()
        if e.errno == errno.EADDRINUSE:
            raise in_use from e
        raise StartupError(f"Can't listen on {host}, port {port}: {e.strerror or e}") from e
    return sock


def _open_socket() -> socket.socket:
    # On IPv6-only networks (common with mobile hotspots), an IPv4-only
    # 0.0.0.0 listener cannot be reached by other devices.  Prefer a dual-stack
    # IPv6 listener when the detected LAN address is IPv6, while preserving an
    # explicitly supplied host value.
    if settings.host == "0.0.0.0" and ":" in settings.local_ip:
        with contextlib.suppress(StartupError):
            sock = _listen("::", settings.port)
            settings.host = "::"
            return sock
    return _listen(settings.host, settings.port)


def _banner() -> str:
    """What to open, and where. The first thing people see."""
    here = "localhost" if settings.host in _EVERY_ADDRESS or settings.local_only else settings.host
    others = settings.share_url
    if settings.local_only and not settings.public_url:
        others = f"can't connect, because of --host {settings.host}"
    lines = [
        f"OmniStream {__version__}",
        "",
        f"On this computer:  http://{here}:{settings.port}  (host a room here)",
        f"Everyone else:     {others}",
    ]
    if settings.public_url:
        lines += ["", "That link works from anywhere, for anyone who has it."]
    if settings.anyone_can_host:
        lines += ["", "Any device on this network can host and choose what plays."]
    if shutil.which("ffmpeg") is None:
        lines += ["", *FFMPEG_HELP.splitlines()]
    lines += ["", "Press Ctrl+C to stop."]
    return "\n".join(["", *(f"  {line}".rstrip() for line in lines), ""])


async def _run(args: argparse.Namespace) -> None:
    """Async entry point — runs uvicorn and, if asked for, the Cloudflare Tunnel."""
    # Apply settings from args
    settings.host = args.host
    settings.port = args.port
    settings.enable_tunnel = args.tunnel
    settings.anyone_can_host = args.anyone_can_host

    # If --play is given, set env var so the lifespan handler picks it up
    if args.play:
        os.environ["OMNI_AUTOPLAY"] = args.play

    # Open the port first, so a busy one is reported before anything else starts.
    sock = _open_socket()

    if settings.enable_tunnel:
        from omnistream.utils.tunnel import start_tunnel
        settings.public_url = await start_tunnel(settings.port)

    print(_banner(), flush=True)

    config = uvicorn.Config(
        "omnistream.api.app:create_app",
        host=settings.host,
        port=settings.port,
        factory=True,
        log_level="warning",
        ws_ping_interval=20,
        ws_ping_timeout=20,
        # Otherwise Ctrl+C waits forever for a phone that has gone out of range.
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(config)
    if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) == signal.SIG_DFL:
        # Closing the terminal window should clean up just like Ctrl+C does.
        # (With nohup the signal is ignored, and stays ignored.)
        asyncio.get_running_loop().add_signal_handler(
            signal.SIGHUP, setattr, server, "should_exit", True
        )
    # Uvicorn accepts a pre-bound socket and closes it during shutdown.
    await server.serve(sockets=[sock])


def main() -> None:
    """Main entry point."""
    args = parse_args()
    setup_logging(args.verbose)
    try:
        asyncio.run(_run(args))
    except KeyboardInterrupt:
        pass
    except StartupError as e:
        sys.exit(f"omnistream: {e}")


if __name__ == "__main__":
    main()

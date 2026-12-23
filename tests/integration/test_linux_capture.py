"""Capturing what a Linux computer is playing, from a real sound server.

This changes the default speakers and microphone, so it only runs on GitHub's
machines (see .github/workflows/ci.yml), never on somebody's own computer.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.conftest import Server, needs_ffmpeg

pytestmark = [
    needs_ffmpeg,
    pytest.mark.skipif(
        sys.platform != "linux" or "GITHUB_ACTIONS" not in os.environ,
        reason="changes the sound settings, so it only runs on GitHub",
    ),
]


def pactl(*args: str) -> str:
    result = subprocess.run(["pactl", *args], check=True, capture_output=True, text=True)
    return result.stdout.strip()


@pytest.fixture
def sound_card() -> Iterator[dict[str, str]]:
    """Made-up speakers, and a microphone that hears a 1000 Hz beep.

    Returns the setting that leads a program with another home folder to them.
    """
    modules = [
        pactl("load-module", "module-null-sink", "sink_name=speakers"),
        pactl("load-module", "module-sine-source", "source_name=microphone", "frequency=1000"),
    ]
    pactl("set-default-sink", "speakers")
    pactl("set-default-source", "microphone")
    info = dict(line.split(": ", 1) for line in pactl("info").splitlines() if ": " in line)
    yield {"PULSE_SERVER": info["Server String"]}
    for module in modules:
        pactl("unload-module", module)


@pytest.mark.parametrize("pactl_works", [True, False])
def test_phones_hear_the_speakers_not_the_microphone(
    start_server: Callable[..., Server],
    sound_card: dict[str, str],
    tone: Path,
    tmp_path: Path,
    pactl_works: bool,
) -> None:
    env = sound_card
    if not pactl_works:  # it's missing on some systems, and too old on others
        broken = tmp_path / "pactl"
        broken.write_text("#!/bin/sh\nexit 1\n")
        broken.chmod(0o755)
        env["PATH"] = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    server = start_server(**env)
    with subprocess.Popen(["paplay", str(tone)]) as player:
        try:
            response = server.post("/api/system-audio/start")
            assert response.status_code == 200, response.text
            phone = server.connect().listen(10, until="audio")
            phone.listen(1)  # let it settle
            assert phone.forget().listen(2).pitch_hz() == pytest.approx(440, abs=3)
        finally:
            player.kill()
            server.post("/api/media/stop")

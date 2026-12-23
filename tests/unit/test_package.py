"""Unit tests for what's inside the package. The first version forgot the web page."""

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import pytest

import omnistream
from omnistream.config import settings

PACKAGE = Path(omnistream.__file__).parent


def test_every_file_the_page_loads_is_there() -> None:
    web = settings.web_client_dir
    page = (web / "index.html").read_text(encoding="utf-8")
    files = re.findall(r'(?:src|href)="((?:js|css)/[^"]+)"', page)
    files += re.findall(r"addModule\('([^']+)'\)", (web / "js/audio-player.js").read_text("utf-8"))
    assert len(files) >= 5
    for name in files:
        assert (web / name).is_file(), name


def test_the_page_works_without_internet() -> None:
    """Fonts or scripts from another site would break it on a plane or a hotspot."""
    for path in settings.web_client_dir.rglob("*.*"):
        text = path.read_text(encoding="utf-8")
        loads = re.findall(r'(?:src=|<link[^>]+href=|url\(|import\()["\']?(https?:[^"\')]+)', text)
        assert not loads, (path.name, loads)


def test_mac_capture_helper_source_is_there() -> None:
    assert (PACKAGE / "native" / "capture_mac.swift").is_file()


def test_version_matches_the_installed_package() -> None:
    try:
        installed = version("omnistream-audio")
    except PackageNotFoundError:
        pytest.skip("running from the source folder without installing")
    assert installed == omnistream.__version__

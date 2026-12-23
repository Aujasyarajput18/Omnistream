"""How well the page keeps time: its real scripts, run by Node.js."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, NamedTuple

import pytest

import omnistream

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")

SCRIPTS = Path(omnistream.__file__).parent / "web" / "js"

SETUP = """
const { path, options } = JSON.parse(process.argv[1]);
const window = {}, console_ = { log() {}, warn() {} };
/** Run the page's script, with stand-ins for what it gets from the browser. */
function load(standIns = {}) {
    const all = { window, console: console_, ...standIns };
    const code = require('fs').readFileSync(path, 'utf8');
    new Function(...Object.keys(all), code)(...Object.values(all));
}
let seed = 1;
/** From 0 to 1, and the same every time. */
const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
"""


def run(script: str, simulation: str, **options: Any) -> Any:
    argument = json.dumps({"path": str(SCRIPTS / script), "options": options})
    result = subprocess.run(
        ["node", "-e", SETUP + simulation, argument],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return json.loads(result.stdout)


# ---------- When each sound is played ----------

# A 6-second song in which every sample's value is its own number, so the output
# shows what is heard when. The page knows what time it is after `readyMs`.
SONG = """
const { block, firstMs, aheadMs, readyMs, outageMs, delays } = options;
load();
const core = new window.PlayoutCore(48000, 48000);
const starts = [];
let late = null, heard = 0, frame = 0, silence = 0;
for (let sample = 0; sample < 6 * 48000; sample += block) {
    const now = sample / 48;
    const roomDelay = now < 2000 ? delays[0] : delays[1];
    if (now >= readyMs) core.setTiming(0, -roomDelay);
    for (; firstMs + frame * 20 - aheadMs <= now; frame++) {
        if (now >= 2000 && now < 2000 + outageMs) continue;  // lost
        const sound = Float32Array.from({ length: 960 }, (_, i) => (frame * 960 + i + 1) / 2 ** 23);
        core.push(firstMs + frame * 20, sound, sound);
    }
    const left = new Float32Array(block), right = new Float32Array(block);
    core.render(left, right, sample / 48000);
    if (late !== null) silence += left.filter((value) => value === 0).length / 48;
    const last = left[block - 1] * 2 ** 23 - 1;
    heard = last < 0 ? 0 : heard + 1;
    if (heard) late = (sample + block - 1) / 48 - roomDelay - (firstMs + last / 48);
    if (heard === 2) starts.push(late);  // the first block fades in
}
console.log(JSON.stringify([starts, late, silence]));
"""

# Browsers ask for 128 samples at a time, or 1024 on pages without HTTPS.
blocks = pytest.mark.parametrize("block", [128, 1024])
# When the song starts, compared to when the browser asks.
first_ms = pytest.mark.parametrize("first_ms", [300, 307, 315, 324, 333])
ON_TIME = pytest.approx(0, abs=0.05)


class Heard(NamedTuple):
    starts: list[float]  # how many ms late the sound was, each time it started
    end: float           # and at the end of the song
    silence_ms: float    # since it first started


def play(
    block: int,
    first_ms: int = 300,
    ahead_ms: int = 200,  # as for files
    ready_ms: int = 0,
    outage_ms: int = 0,
    delays: tuple[int, int] = (100, 100),
) -> Heard:
    return Heard(*run(
        "playout-engine.js", SONG, block=block, firstMs=first_ms, aheadMs=ahead_ms,
        readyMs=ready_ms, outageMs=outage_ms, delays=delays,
    ))


@blocks
@first_ms
def test_a_song_starts_exactly_on_time(block: int, first_ms: int) -> None:
    assert play(block, first_ms) == ([ON_TIME], ON_TIME, 0)


@blocks
@pytest.mark.parametrize("ready_ms", [390, 405, 417, 480])  # the first bit is due after 400 ms
def test_someone_who_joins_during_a_song_starts_exactly_on_time(block: int, ready_ms: int) -> None:
    assert play(block, ready_ms=ready_ms) == ([ON_TIME], ON_TIME, 0)


def test_sound_that_arrives_a_little_late_is_still_heard() -> None:
    """Live sound does, until the room delay has grown to what the newest phone needs."""
    heard = play(128, ahead_ms=-105)  # 5 ms after it should have been heard
    assert heard.silence_ms < 100  # skipping to the right moment every time costs 1700


@blocks
@first_ms
def test_the_sound_comes_back_exactly_on_time_after_an_outage(block: int, first_ms: int) -> None:
    heard = play(block, first_ms, outage_ms=600)
    assert (heard.starts, heard.end) == ([ON_TIME, ON_TIME], ON_TIME)


@blocks
@first_ms
def test_a_much_longer_room_delay_takes_one_jump(block: int, first_ms: int) -> None:
    heard = play(block, first_ms, delays=(100, 150))
    assert (heard.starts, heard.end) == ([ON_TIME, ON_TIME], ON_TIME)
    assert heard.silence_ms == pytest.approx(50, abs=1)


@blocks
@pytest.mark.parametrize("delays", [(100, 110), (110, 100)])
def test_a_small_change_of_the_room_delay_is_not_heard(
    block: int, delays: tuple[int, int]
) -> None:
    heard = play(block, delays=delays)
    assert (heard.starts, heard.silence_ms) == ([ON_TIME], 0)
    assert heard.end == pytest.approx(0, abs=2.5)  # it's nudged there


# ---------- What time it is on the computer ----------

# A phone with a clock 5 seconds behind joins. Its page is still loading when the
# first reply arrives, and its Wi-Fi sleeps between messages, which delays most replies.
JOINING = """
const events = [];
let now = 0;
const later = (run, ms) => events.push({ time: now + ms, run });
load({
    WebSocket: { OPEN: 1 },
    Date: { now: () => Math.floor(now) },
    setTimeout: later,
    setInterval: (run, ms) => later(function again() { run(); later(again, ms); }, ms),
});
const client = new window.SyncClient();
client.start({
    readyState: 1,
    send(text) {
        const { t0 } = JSON.parse(text);
        const there = 2 + 3 * random(), back = 2 + (random() < 0.6 ? 60 : 3) * random();
        const t1 = now + there + 5000;
        const reply = { type: 'clock_sync_res', t0, t1, t2: t1 };
        later(() => client.handleMessage(reply), there + back);
    },
});
const errors = [];
for (let second = 1; second <= 60; second++) {
    for (;;) {
        events.sort((a, b) => a.time - b.time);
        if (events[0].time > second * 1000) break;
        const { time, run } = events.shift();
        now = time > 0 && time < options.busyMs ? options.busyMs : time;
        run();
    }
    errors.push(client.offset - 5000);
}
console.log(JSON.stringify(errors));
"""


@pytest.mark.parametrize("busy_ms", [0, 60, 250])
def test_a_phone_knows_the_time_within_a_second_of_joining(busy_ms: int) -> None:
    errors = run("sync-client.js", JOINING, busyMs=busy_ms)
    assert max(map(abs, errors)) < 2


# ---------- How long the phone takes to make a sound ----------

# Asks the browser every 100 ms, for 15 seconds. The answers are up to 3 ms off,
# and every tenth one, including the first, is 30 ms off.
SOUND_CARD = """
let now = 1000;
load({ performance: { now: () => now }, Date: { now: () => now } });
const player = new window.OmniAudioPlayer();
player.setClock(() => ({ offset: 0, ready: true }));
const errors = [];
for (let i = 0; i < 150; i++, now += 100) {
    const second = i / 10;
    const playing = second >= options.playsAfter;
    const delay = (second < 5 ? 40 : second < 10 ? 55 : 240) + options.playsAfter * 1000;
    const wrong = i % 10 ? 6 * random() - 3 : 30;
    const heard = playing ? now - delay - wrong : 1000;
    player.audioContext = {
        state: playing ? 'running' : 'suspended',
        getOutputTimestamp: () => ({ performanceTime: now, contextTime: heard / 1000 }),
    };
    player._pushTiming();
    errors.push(player._ctxToServerMs === null ? null : player._ctxToServerMs - delay);
}
console.log(JSON.stringify(errors));
"""


@pytest.mark.parametrize("plays_after", [0, 2])  # phones may need a tap before they play
def test_a_few_wrong_answers_from_the_browser_do_not_matter(plays_after: int) -> None:
    errors = run("audio-player.js", SOUND_CARD, playsAfter=plays_after)
    start = plays_after * 10
    assert errors[:start + 2] == [None] * (start + 2)  # it takes the middle one of three
    assert max(map(abs, errors[start + 2:50])) < 3.5
    # The delay grows by 15 ms, then a lot: somebody connected Bluetooth headphones.
    assert max(map(abs, errors[60:100])) < 3.5
    assert max(map(abs, errors[103:])) < 3.5

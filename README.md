# OmniStream

[![PyPI](https://img.shields.io/pypi/v/omnistream-audio)](https://pypi.org/project/omnistream-audio/)
[![Python versions](https://img.shields.io/pypi/pyversions/omnistream-audio)](https://pypi.org/project/omnistream-audio/)
[![Tests](https://github.com/Aujasyarajput18/Omnistream/actions/workflows/ci.yml/badge.svg)](https://github.com/Aujasyarajput18/Omnistream/actions/workflows/ci.yml)

**Play one computer's audio on everyone's phone, in sync, over Wi-Fi.**

One laptop hosts. Everyone else scans a QR code and listens in their phone's browser, on their own headphones. No app, no account, no Bluetooth pairing. It doesn't need internet either: the same Wi-Fi or a phone's hotspot is enough.

<img src="https://raw.githubusercontent.com/Aujasyarajput18/Omnistream/main/docs/screenshot.png" width="700" alt="The host's page with a room code, four people listening and a file playing, next to a phone playing the same song.">

## Good for

- **Movie night:** one laptop with weak speakers, five people with earbuds.
- **Road trips and trains:** one downloaded playlist or film, several pairs of headphones.
- **Study groups:** shared focus music that nobody else in the library hears.
- **No speaker around:** everyone's phone becomes one.

## Quick start

You need Python 3.11 or newer and [FFmpeg](https://ffmpeg.org):

```bash
brew install ffmpeg        # macOS
sudo apt install ffmpeg    # Ubuntu, Debian
winget install ffmpeg      # Windows
```

Install OmniStream with [pipx](https://pipx.pypa.io), or with `pip` in a virtual environment:

```bash
pipx install omnistream-audio
```

Start it:

```bash
omnistream
```

```
  OmniStream 0.1.0

  On this computer:  http://localhost:8000  (host a room here)
  Everyone else:     http://192.168.1.42:8000

  Press Ctrl+C to stop.
```

1. On this computer, open `http://localhost:8000` and choose **Host a room**.
2. Choose **Show QR** and let everyone scan it. The room code and the link work too.
3. Drop in an audio file, or choose **Capture system audio** to send everything this computer plays.

If your computer asks whether Python may accept incoming connections, allow it. Phones can't connect without that.

With [uv](https://docs.astral.sh/uv/), `uvx omnistream-audio` runs it without installing anything.

## What works where

| | Host | Listener |
|---|---|---|
| macOS | Files. System audio on macOS 13 or newer, or with BlackHole | Safari, Chrome, Firefox |
| Linux | Files. System audio through PulseAudio or PipeWire | Any current browser |
| Windows | Files. System audio if your sound card has Stereo Mix | Any current browser |
| iPhone, iPad | | Safari |
| Android | | Chrome |

OmniStream is young, and it's developed on a Mac. If something doesn't work on your computer or phone, please [open an issue](https://github.com/Aujasyarajput18/Omnistream/issues).

## Sending everything your computer plays

Not only files: a film, a game, Spotify or a browser tab.

**macOS 13 or newer.** Choose **Capture system audio**. The first time, OmniStream builds a small helper, which takes about 30 seconds and needs Apple's Command Line Tools (`xcode-select --install`). macOS then asks to allow **Screen & System Audio Recording** for the app you started OmniStream from, such as Terminal. Allow it in System Settings → Privacy & Security, then restart OmniStream.

**Older macOS, or without that permission.** Install the free [BlackHole](https://github.com/ExistentialAudio/BlackHole) audio driver with `brew install blackhole-2ch`. In Audio MIDI Setup, create a Multi-Output Device with both your speakers and BlackHole 2ch. OmniStream switches to it while capturing, and back when you stop. This way has more delay and can drop audio.

**Linux.** Nothing to set up on desktops with PulseAudio or PipeWire.

**Windows.** Turn on Stereo Mix: Settings → System → Sound → More sound settings → Recording, right-click the list, choose Show Disabled Devices, then enable Stereo Mix. Not every sound card has it. Playing files works without it.

## Rooms

| Who can join | What happens |
|---|---|
| Anyone with the code | People join straight away. |
| Only people I approve | You see a request for each person and let them in or not. |
| Invite link only | The code alone isn't enough. People need your link or QR code. |

A room holds 50 people, counting you. `OMNI_MAX_USERS_PER_ROOM` changes that.

## Who can do what

- **Only the computer running OmniStream can host** and choose what plays. Everyone else can only listen. `omnistream --anyone-can-host` changes that, for example when you run it in Docker or on a computer without a screen.
- **While a private or invite-only room is open, only the people in it can listen.** Otherwise, anyone on your network who opens the page can.
- **Nothing leaves your network** unless you start OmniStream with `--tunnel`.
- On your own network the audio isn't encrypted, so don't play anything secret on public Wi-Fi.

## Over the internet (experimental)

```bash
omnistream --tunnel
```

This opens a public address through [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/trycloudflare/), and needs `cloudflared` installed. Anyone who has the address can open the page, so use a private room.

## Settings

| Option | What it does |
|---|---|
| `--play FILE` | Start with this file already playing |
| `--port 9000` | Use another port (default: 8000) |
| `--host 127.0.0.1` | Listen on one address only (default: all of them) |
| `--tunnel` | Also share over the internet |
| `--anyone-can-host` | Let any device on the network host and choose what plays |
| `-v`, `--verbose` | Show more detail in the terminal |

These can only be set as environment variables:

| Variable | Default | What it does |
|---|---|---|
| `OMNI_LOCAL_IP` | detected | The address in the link and QR code, if OmniStream picks the wrong one |
| `OMNI_ALLOWED_HOSTS` | none | Domain names you open OmniStream under, separated by commas |
| `OMNI_MAX_USERS_PER_ROOM` | `50` | Most people in one room, counting the host |
| `OMNI_CHANNELS` | `2` | `1` sends mono, which halves the network traffic |
| `OMNI_SAMPLE_RATE` | `48000` | Audio sample rate in Hz |

Capturing system audio on a Mac without BlackHole needs the default channels and sample rate.

## If something's wrong

**Phones can't open the page.** They have to be on the same Wi-Fi as the computer. Guest and public networks often keep devices apart; a phone's hotspot gets around that. Also check that your computer's firewall lets Python accept connections.

**No sound on a phone.** Tap **Tap to turn on sound** if it's there: browsers wait for a tap before playing. On an iPhone, also try turning silent mode off.

**The sound stops when a phone locks.** Phones usually pause web pages when the screen turns off. Keep the page open, and set the screen to stay on longer.

**One phone is behind the others.** Bluetooth earbuds play sound late. On that phone, choose **Bluetooth** under Headphone delay, then move the slider until it lines up.

**The sound is choppy.** Files keep playing through Wi-Fi stalls of up to about 0.2 seconds. If it still breaks up, move closer to the router. Each listener needs about 1.6 Mbit/s, so 50 need about 80.

**A film's sound is late.** Phones play a little after the picture: roughly 0.1 seconds, or 0.3 once someone picks Bluetooth. Some players can shift the sound to make up for it. In VLC it's called Track Synchronization.

**"Port 8000 is already in use".** Another program has it, maybe another OmniStream. Use `omnistream --port 9000`.

## How it works

FFmpeg turns the audio into raw 48 kHz stereo, cut into 20 ms packets. Each packet carries the moment it should be heard, by the computer's clock, and goes to every phone over a WebSocket.

Each phone keeps measuring how far its own clock is from the computer's, much like NTP does. It plays every packet at that moment plus one delay shared by the whole room, and nudges its speed by up to 0.5% to stay on time. The delay adapts to the slowest listener, so someone with Bluetooth earbuds stays in sync with everyone else.

In tests on one computer, Chrome, Firefox and Safari's engine mostly played within 5 ms of each other, right from joining. That relies on what each browser says about its own sound delay, and over real Wi-Fi it also depends on the network. The player shows its timing error under **Connection details**.

<details>
<summary>Packet format</summary>

Every packet is a 16-byte header, big-endian, followed by the audio (signed 16-bit PCM):

| Bytes | Content |
|---|---|
| 0 | Version (2 bits), padding (1 bit), type (5 bits) |
| 1 | Channel ID |
| 2–3 | Sequence number |
| 4–11 | When it should be heard, in microseconds since 1970 |
| 12–13 | Payload length |
| 14 | Flags |
| 15 | Reserved |

</details>

## Development

```bash
git clone https://github.com/Aujasyarajput18/Omnistream.git
cd Omnistream
./scripts/setup.sh           # creates .venv and installs everything
source .venv/bin/activate
omnistream
```

On Windows, use `python -m venv .venv`, `.venv\Scripts\activate` and `pip install -e ".[dev]"` instead of the script.

Before you open a pull request, please run:

```bash
pytest
ruff check
mypy
```

Some tests need FFmpeg or [Node.js](https://nodejs.org), and are skipped without them.

The server is in `src/omnistream` (FastAPI, one process, no database) and the page in `src/omnistream/web` (plain HTML, CSS and JavaScript, no build step).

If macOS won't let the server open a port from your editor's terminal, run it from Terminal.app, or run `./scripts/fix-macos-network.sh` once.

### Ideas for later

- Opus encoding, to use far less of the network
- Pause and seek for everyone at once
- Several channels, so groups can hear different things
- Installing the page on a phone's home screen

## License

[MIT](https://github.com/Aujasyarajput18/Omnistream/blob/main/LICENSE) © Aujasya Rajput

# Changelog

## 0.1.0

The first release on PyPI, as `omnistream-audio`.

If you've been running OmniStream from GitHub, these things are different:

- **Installing.** `pipx install omnistream-audio` gives you an `omnistream` command, with the web page included. In the repository, the code moved from `server/` to `src/`. Run `./scripts/setup.sh` again in an existing checkout.
- **Only the computer running OmniStream can host.** Before, anyone on the network could make a room and choose what plays. Start it with `--anyone-can-host` to allow that again.
- **No public address unless you ask.** Before, OmniStream opened a Cloudflare Tunnel by itself if `cloudflared` was installed. Now it needs `--tunnel`.
- **Uploaded files are deleted when OmniStream stops.** Before, they piled up in a `media` folder.
- **Settings that did nothing are gone:** the ones for UDP ports, Opus, room expiry, request timeouts and the beacon interval.

### Fixed

- Stop and Ctrl+C hung while a file was playing, on Python 3.11 to 3.13.
- One phone with a bad connection could silence everyone else.
- The link and QR code could show an address that phones can't reach, such as a virtual machine's.
- People who hadn't been let in could hear a private room, and any website you visited could control OmniStream.
- Starting a song with `--play` showed every listener where it's stored on your computer, folder names included.
- Every song started up to 20 ms out of sync, and a slow phone that joined could stay that far off for half a minute. Now everyone is within a few milliseconds from the start.
- Invite-only rooms couldn't be joined with the link the page copies.
- A file that can't be played said "streaming" and played nothing. Now the page says what's wrong.
- On Linux, capturing system audio could record the microphone if `pactl` was missing or older than version 15.
- On Windows, the page said system audio was ready without checking for a Stereo Mix device.
- On Windows with Python 3.11 or 3.12, listeners could be up to 16 ms apart, because the clock there moves in steps.
- `--play` failed for files with a colon in the name, such as `Live: Part 1.mp3`.
- After a wrong server address, the page connected to a different server without saying so.
- Nothing on the page worked in browsers that block all cookies.
- `OMNI_MAX_USERS_PER_ROOM` had no effect.

### Better

- Songs start without a break, and files keep playing through Wi-Fi stalls of up to 0.2 seconds.
- Phones reconnect by themselves, without another tap.
- The host can reload the page without losing the room.
- Room codes no longer use characters that look alike, such as O and 0.
- The terminal shows which address is for you and which is for everyone else, and explains missing FFmpeg, busy ports and settings it can't use.

# bay-capture

Capture everything GSPro writes during a round, losslessly, and build live
displays on top of it: a scoreboard, a TV feed, a floor projection over the mat,
an iPad remote, and an MCP server so an AI assistant can answer questions about
your rounds.

## Set it up with an AI agent

This is meant to be set up with an AI agent (Claude Code or similar) working beside you: every sim's
screens and hardware differ, and the agent can check each step. Clone this repo, point the agent at
its folder, and say (it fetches the other repos itself, after asking where):

> Read SETUP.md and set this up with me. I want: (the features you want).

[SETUP.md](SETUP.md) is the guide it follows. If you would rather do it by hand, it is the same guide.

## About

Built on one sim (GSPro, a Uneekor EYE MINI, four screens and a ceiling projector).
Expect to adapt it to your setup, ideally with your own AI assistant reading this repo
alongside you.

## What it captures

| Source | Collector | What's in it |
|---|---|---|
| `output_log.txt` (release) / `Player.log` (Public Beta) | `mcp/collector.py` / `mcp/collector_beta.py` | Every line, verbatim: shots, ball flight, positions, lies, scores, putts, gimmes, round and hole boundaries |
| `currentRound.dat`, `Settings.vgs` | `mcp/round_file_collector.py` | GSPro's own per-shot records (player names, start/end surfaces) and the round's rotation style |
| The launch monitor's Open Connect link (optional) | `mcp/wire_collector.py` | Club speed and path, and GSPro's pre-shot club / lie / distance |
| GSPro's Streamer API, a WebSocket on this PC (GSPro 4.2.2 and later) | `mcp/streamer_collector.py` | Every message, verbatim: whose turn it is, the ball-lie slope, penalties waiting on relief, strikes and finished holes, as they happen |
| GSPro's screen (optional) | `mcp/hud_collector.py` | The wind banner, and the ball-lie slope (UP/RIGHT) where the Streamer API does not give it; read by glyph templates (`mcp/hud_read.py`), not OCR |

**The log alone gives you most of the value** -- rounds, shots, scores, putts,
GIR/FIR, skins, closest to the pin. The Streamer API makes the live turn quicker and surer, and needs
nothing set up: with an older GSPro its collector waits and the log is used as before. The wire collector needs Npcap and Wireshark
and has only been used with a Uneekor launcher.

GSPro overwrites its log every launch and keeps no history of its Streamer messages, so a round is only
fully captured if the collectors are running while it is played. Everything lands in one SQLite file
(`mcp/gspro.sqlite`), and the raw lines there are the permanent record.

See [docs/GSPRO_INTEGRATION.md](docs/GSPRO_INTEGRATION.md) for exactly what is
read from GSPro and how, and what this project never touches.

## How it fits together

```
raw capture  ->  projection  ->  apps
```

- **Raw capture** stores every line and file version exactly as GSPro wrote it. No parsing.
- **Projection** (`mcp/projector.py`) turns raw lines into rounds, shots, holes and
  players. All the GSPro knowledge lives here. A parser fix is applied to history
  with `python mcp/projector.py --replay`, because the raw data is never thrown away.
- **Apps** read the structured tables: `dashboard/api.py` (the dashboard's data API),
  `mcp/server.py` (MCP server). The golf rules (`bay-rules`), a read-only API for other apps
  (`bay-api`), the TV picture (`bay-tv`), floor projection (`bay-floor`), iPad remote
  (`bay-remote`), dashboard pages (`bay-scoreboard`) and the session health panel (`bay-ops`)
  are sibling repos, run as services alongside it. Scores and statistics need `bay-rules`
  running.

## Requirements

- Windows, GSPro 4.x, Python 3.11+
- The basic setup (rounds, scores, scoreboard) needs no Python packages and no extra hardware
- Optional features have their own: ffmpeg with a hardware H.264 encoder (TV picture), a projector
  (floor), a tablet (remote), screen-capture packages (wind, and the lie slope before GSPro 4.2.2), Wireshark + Npcap (club data)

## Look first, with no GSPro needed

Build a demo database from the test fixtures (needs `bay-rules`, `bay-api` and
`bay-scoreboard` beside this folder):

```
python tests/run_fixtures.py --demo
```

It prints the PowerShell commands that serve the demo's API (port 7496) and dashboard pages
(port 7495); then browse to http://localhost:7495/history.

## Running it

[SETUP.md](SETUP.md) covers configuration and each feature. Once set up,
`bay-ops\start_managed.bat` starts every enabled service and the health panel at
http://localhost:7481, which says what is running, what is capturing, and what to do about anything
that is not. Start it before or after GSPro; just do not leave it off while you play.

## Your home network only

The services listen on your network so an iPad, a TV or a phone can use them. There is no
password: **any program or person on that network can read your rounds and control the sim**
(type into GSPro from the iPad remote, start and stop services). So:

- Do not forward these ports on your router.
- Do not run it on guest, public or shared Wi-Fi.

What is checked, with nothing for you to set up: web pages. A site open in a browser on your
network cannot call these services (`webguard.py` accepts only this PC's name or a private
address, and only the suite's own pages), and the iPad remote accepts only the keys its page
has buttons for. Reaching the PC by another name, such as a VPN's? Set the
`GSPRO_ALLOWED_HOSTS` environment variable to it (comma separated for several).

Several bays on one network, or customers on it, need more than this.

## Your data stays yours

Personal data never goes in the repo. `.gitignore` keeps out:

- `config.toml` -- your machine's settings
- `local/` -- screenshots of your screens, your logo, anything personal
- `*.sqlite`, `*.pcapng`, `logs/` -- everything captured, including your players' names

`Settings.vgs` holds every saved GSPro player profile *with email addresses*. Only
its game settings are ever parsed.

## Tests

`tests/fixtures/` holds real rounds -- an everyday two-player round, real-putt
mode, gimmes and mulligans, a scramble -- scrubbed of names, account IDs and
emails by `tests/scrub.py`.

```
python tests/run_fixtures.py            # replay each through the projector, compare
python tests/make_fixture.py --help     # make a fixture from a round of your own
```

When a GSPro update changes the log, a scrubbed fixture of a round that broke is
the most useful thing you can share.

## Status

In regular use on the author's sim, including league nights, and tried once on a single-screen PC
with mouse play. Not tested on other launch monitors, other GPUs, or other screen layouts. Issues and
fixtures welcome; support is best-effort, and setup help is your agent's job.

## Licence

Copyright (C) 2026 hunbelievable.

Code: [GNU AGPL-3.0-or-later](LICENSE). Writing and measurements (this README and `docs/`): [CC BY-SA 4.0](LICENSE-DOCS).
Use it, change it, share it. Anything built from it must be released under the same terms, with its source,
including a modified copy that is run as a hosted service.

GSPro, Uneekor and SGT are trademarks of their respective owners. This project is
independent and not affiliated with or endorsed by any of them.

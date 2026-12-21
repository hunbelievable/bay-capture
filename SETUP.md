# Setting up a sim

Written to be followed by an AI agent working with the sim's owner. A person doing it by hand reads
the same steps. Do the basic setup first and prove it, then add one feature at a time.

## For the agent

- Read each repo's `README.md` before changing its code or config; running its read-only checks first is fine.
- Ask the owner what the steps below say to ask. Do not guess screens, hardware or file locations.
- Change only `config.toml` files (git-ignored). Put only the settings that differ from
  `config.example.toml`. Lists replace the default list as a whole.
- GSPro's own files are read-only. Never write in its folders.
- Everything captured holds players' names: databases, logs, screenshots and `local/` stay on this PC.
- Do not start the wire collector to test something: each start deletes the previous session's
  packet capture.
- After changing a setting, restart the services that read it, then start a new round.
- Prove each step with the check given, and say plainly when a check fails.

## What is tested

One sim (GSPro 4.x, a Uneekor EYE MINI, an NVIDIA GPU, 2880x2160 and 3840x2160 screens) and one
trial on a single-screen PC (2560x1440, mouse play, no launch monitor). Other launch monitors, GPUs
and screen layouts are untested. Tell the owner which parts of their setup are new ground.

## What each feature needs

The repos live side by side in one folder, with their names unchanged. You clone them (basic setup,
step 1, and "Adding features" below); the owner does not.

| Feature | Repos | Service keys | Also needs |
|---|---|---|---|
| Basic: rounds, scores, scoreboard | bay-capture, bay-rules, bay-api, bay-ops, bay-scoreboard | in the default | nothing more |
| TV picture | bay-tv | `tv` | ffmpeg with `ddagrab` and a hardware H.264 encoder |
| Floor projection | bay-floor | `floor` | a projector, Chrome |
| iPad remote | bay-remote | `ipad` | its Python packages, a tablet |
| Live turn, penalties and lie slope from GSPro itself | (capture repo) | `streamer`, in the default | GSPro 4.2.2 or later; nothing to set up |
| Wind (and lie slope before GSPro 4.2.2) | (capture repo) | `hud` | `mss`, `Pillow`, character templates for the screen size |
| Club data | (capture repo) | `wire` | Npcap and Wireshark, a launch monitor on Open Connect |
| CPU log | (capture and Ops) | `cpu` | nothing more |

## Requirements

Windows, GSPro 4.x, Git, and Python 3.11 or later. The session launcher runs the `python` found on
`PATH`, so install packages into that one. A path under `WindowsApps` is the Python installed from the Microsoft Store: that is fine if `python --version` shows 3.11 or later and `pip` works. The basic setup needs no packages.

```powershell
python --version
(Get-Command python).Source
```

The second line shows which `python` is first on `PATH`: that is the one the launcher will use. If it
is not the Python you meant (for example, a different install than the one you tested with), fix
`PATH` before going on.

## Basic setup

1. **Get the code.** Check Git is installed (`git --version`). This repo was probably cloned already,
   so its parent folder is the one to use. Tell the owner that folder and ask before cloning the
   other repos, even if the owner's request already covered this one. Then,
   from that parent folder, clone each of the other basic repos that is not there yet, from the same
   GitHub account as this one and keeping their names:

   ```powershell
   git clone https://github.com/hunbelievable/bay-rules
   git clone https://github.com/hunbelievable/bay-api
   git clone https://github.com/hunbelievable/bay-ops
   git clone https://github.com/hunbelievable/bay-scoreboard
   ```

   Clone only these repos, never anything else. If a clone fails, say so and stop.
2. Check the code on this PC before involving GSPro (run from `bay-capture`):

   ```powershell
   python tests/run_fixtures.py
   ```

   Each fixture prints `ok`, then `All N fixtures match.` Anything else names what differs: stop and
   tell the owner.

   **Optional, and the safest first look:** see a working scoreboard before GSPro is involved.
   `python tests/run_fixtures.py --demo` builds a demo database and prints the PowerShell commands that
   serve it (the API on port 7496, the pages on 7495). Run them in two windows and open
   `http://localhost:7495/history`. Stop each with Ctrl+C. It touches nothing of GSPro's or yours: it writes only to `local/demo` in this repo (git-ignored).

3. **Find the course folder.** Ask the owner to load any course in GSPro once. Then:

   ```powershell
   Select-String -Path "$env:USERPROFILE\AppData\LocalLow\GSPro\GSPro\Player.log" -Pattern "Loading Course file" | Select-Object -Last 1
   ```

   If it finds no line, GSPro has not loaded a course since it started: ask the owner to load one and
   try again. If `Player.log` is missing, the folder is not there: ask where GSPro keeps it.
   The line names a `.gkd` file inside the course's own folder, for example
   `D:\GSpro_Courses/mycourse/mycourse.gkd` (GSPro mixes `\` and `/`). The course folder is the folder
   that holds the course's own folder: `D:\GSpro_Courses` in that example. If it is not the
   default (`C:\GSProV1\Core\GSP\Courses`), set it in `bay-capture\config.toml`:

   ```toml
   [paths]
   gspro_courses = 'D:\the\folder\you\found'
   ```

4. Check what a session would start (from `bay-ops`). Every line must say `ok`:

   ```powershell
   python manager.py --plan
   ```

   A line that does not say `ok` names the missing script or folder: the repos are not side by side
   with their original names, or a path in `config.toml` is wrong. Fix that, then run it again.
   `ok` means the script is there; it does not check the course folder (step 3) or that GSPro runs.

5. Start the session (from `bay-ops`). It starts the services and the health panel, then opens the
   scoreboard in Chrome (the path is `[paths] chrome` in `bay-ops\config.example.toml`; without Chrome
   it uses your default browser):

   ```powershell
   .\start_managed.bat
   ```

   Windows may ask to let Python through the firewall: allow **private networks only**.

6. **Prove it.** Ask the owner to start a new round and hit a few shots (mouse play will do).
   - Health panel, `http://localhost:7481/`: the capture services are running, none stalled.
   - `http://localhost:7486/v1/state`: a `round`, a `last_shot`, and a `turn` whose `par` matches
     GSPro. The course's name appears once the course files have been captured (the first round on a
     new course may show none).
   - With GSPro 4.2.2 or later: the panel's "Streamer collector" reads "Listening to GSPro", and in `/v1/state` the
     `turn` has `"source": "feed"` and `screen.lie` has `"source": "streamer"`. On an older GSPro the collector
     reads "Waiting for a GSPro with the Streamer API", which is normal: everything else works from the log.
   - `http://localhost:7485/scoreboard`: the scores match GSPro's.
   - From a phone or tablet on the home network: `http://<this PC's address>:7485/`. Find the address
     with `ipconfig` (the IPv4 address of the adapter on your home network; the health panel at
     `http://localhost:7481/` also shows it). The phone must be on the same Wi-Fi. If it cannot
     connect, check that Windows allowed Python through the firewall on **private networks** (step 5).

The first run also captures GSPro's previous log, so a round from it may appear dated today.

## Adding features

First clone the feature's repo (the table above) beside the others, as in basic setup step 1, for
example `git clone https://github.com/hunbelievable/bay-tv` from the parent folder. Then add the
service key to `[services] enabled` in `bay-ops\config.toml`, writing the whole list. The
default list is in `bay-ops\config.example.toml`. Each feature repo's port is already in that file.

```toml
[services]
enabled = ["collector", "collector_beta", "round_files", "course", "streamer", "projector", "context",
           "api", "api_v1", "scoreboard", "tv"]
```

Then stop the session from the health panel and start it again. **Once `streamer`, `wire` or `hud` is on, keep
it on:** what is not captured live is gone.

### TV picture (`tv`)

Ask: which screen GSPro is on and its resolution; the GPU's make; where ffmpeg is.

1. Copy `bay-tv\config.example.toml` to `config.toml` if there is none, and keep only the settings
   that differ. In it: `[screen] gspro_size` (width and height, as `[2880, 2160]`), `[paths] ffmpeg` if it is not on `PATH`, and for
   AMD or Intel the `[tv] encoder_args` shown in the example (both untested). A larger size or frame
   rate may need another `level` and matching `codec`.
2. Prove: open `http://localhost:7485/tv` while GSPro is up; the picture moves.
   `http://localhost:7482/health` says which screen was found (`output_note`) when it does not.

The picture is the whole screen, so anything covering GSPro shows. With one screen, watch the TV tab
on another device. Two screens of the same size cannot be told apart.

### Floor projection (`floor`)

Ask: how the projector is connected or cast, where the mat and launch monitor sit.

1. Enable it, open `http://localhost:7483/` (or run `bay-floor\open_floor.bat`), put that window on
   the projector, and press "Go fullscreen".
2. Open `/?grid`, photograph the floor from above, and read the canvas coordinates of the mat and the
   hitting area. Set `[floor.layout]`, `[floor.hit_area]` and `[floor.hit_bars]` in
   `bay-floor\config.toml`. `/?debug` outlines and names every tile.
3. Prove: with a round in play, the player, distance and score match GSPro. The dot at the top right is
   green.

The wind tile stays blank without `hud`; so do the lie tiles on a GSPro older than 4.2.2. A projector is a second screen: with one monitor the
floor needs one, or casting.

### iPad remote (`ipad`)

Ask: the tablet, and confirm that anyone on the home network may then control GSPro.

1. `pip install -r requirements.txt` in `bay-remote`.
2. Enable it and open `http://<this PC's address>:7484/` on the tablet.
3. **Required: check the screen regions** on this sim, as in
   [bay-remote's README](../bay-remote/README.md#setup-check-the-screen-regions):
   `python ipad_check.py` with GSPro open, look at the picture it writes, and set any box that misses.
4. Prove, with the owner watching GSPro: a key (aim), a drag on the minimap, the scoreboard tab.

Keys, taps and drags bring GSPro to the front first. The relief view was built against GSPro 4.1.9
and is not confirmed on later builds; check it the first time GSPro asks where a ball should go.

### Wind and lie slope off the screen (`hud`)

GSPro 4.2.2 and later gives the lie slope through its Streamer API, so there `hud` is needed for the wind only.

Ask: the size or sizes GSPro runs at.

1. `pip install -r mcp/requirements.txt` in `bay-capture`.
2. With the lie panel and the wind banner on screen: `python mcp/hud_collector.py --snapshot lie`.
   Read the strips' corners off the saved picture into `[hud.regions."WIDTHxHEIGHT"]` (examples and
   the meaning of `still_box` are in `config.example.toml`). Regions exist for 2880x2160 and
   3840x2160.
3. Enable `hud` and play some shots with differing lies and wind.
4. Character templates ship for 2880x2160 and 3840x2160 (`mcp/hud_glyphs`). For another size, build
   them from the captured strips, once for `lie` and once for `wind` (untested on other sizes):

   ```powershell
   python mcp/hud_read.py learn --region lie
   ```

   Look at the sheet it saves in `local/hud_learn/`, then name each numbered shape:

   ```powershell
   python mcp/hud_read.py label --region lie 0=8 1=. 2=°
   ```

   ```powershell
   python mcp/hud_read.py check --region lie
   ```

   Then re-read what was stored: stop the projector, run `python mcp/projector.py --replay-hud`.
5. Prove: `screen.wind` in `/v1/state` matches GSPro's screen, and `screen.lie` too.

### Club data (`wire`)

Ask: the launch monitor and its software. Only a Uneekor launcher has been used.

1. Install Npcap (with loopback support) and Wireshark.
2. In `bay-capture\config.toml` check `[paths] tshark` and `dumpcap`,
   `[ports] open_connect` (the port the launcher talks to GSPro on) and `[launch_monitor]`.
3. Enable `wire`; connect the launcher after GSPro is up.
4. Prove: after a real swing, `club` in `/v1/state` names the selected club, and the shot in
   `/v1/rounds/{id}/shots` has `club` data. Which figures exist depends on the launch monitor.

### Verify page, bots, recordings, MCP

The Verify page (`/verify`) works with the basic set. The MCP server (`mcp/server.py`, needs
`mcp/requirements.txt`) lets an assistant ask about rounds.

## Updating from an earlier version

The repos must be updated together. With the session stopped and no round in play:

1. In each repo folder run `git pull --ff-only`. Your `config.toml` files and the database are not touched.
2. If `bay-ops\config.toml` has its own `[services] enabled` list, add `"streamer"` after `"course"`: your list
   replaces the default one, so the new collector does not run without this.
3. From `bay-ops` run `python manager.py --plan`: every line says `ok` and `streamer` is among them.
4. Start the session. The first start works every stored round out again, so older rounds may take a
   little while to reappear. Stored rounds and the raw capture are kept.

## Scoreboard extras

- The league page shows a standings page you embed: `[league] embed_url` in
  `bay-scoreboard\config.toml`. Empty, it says none is set.
- A TV or tablet showing the dashboard can be installed as an app. Keeping its screen awake needs the
  address added to Chrome's "Insecure origins treated as secure" flag on that device.

## One screen

GSPro covers the only screen during play, so view the scoreboard and TV tab on another device, and
expect the TV picture and the remote's map to show whatever is on top.

## Network and privacy

The services answer on the home network with no password. Do not forward their ports, and do not use
guest or public Wi-Fi: see "Your home network only" in [README.md](README.md). Who may read the API
is set in `bay-api\config.toml` under `[access]`. Several bays or customers on one network need more than this.

## When something is wrong

| Symptom | Look at |
|---|---|
| Anything not running | the health panel (`:7481`) and `bay-capture\logs\services\<key>.log` |
| No round | are both log collectors and the projector running, and was GSPro started after them or its log still there? |
| "Streamer collector" waiting while GSPro is open | GSPro must be 4.2.2 or later (its `Player.log` names it on the `GSPro Version:` line); another program may hold port 8095, which `Player.log` reports as "Streamer API: port 8095 is in use" |
| No par or no turn | the course folder (basic setup, step 3); restart the session and start a new round |
| Scoreboard empty, round exists | bay-rules and `api_v1` running; `http://localhost:7486/v1/health` |
| A page elsewhere is refused | open it by this PC's address or name; see `GSPRO_ALLOWED_HOSTS` in the README |
| A port differs from the default | every `[…] port` that names a service must match that service's own setting, and the API's `[access] app_ports` |

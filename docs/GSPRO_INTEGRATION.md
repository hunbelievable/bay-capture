# What this project reads from GSPro, and how

Written for anyone deciding whether to run this.
Everything below is local to the sim PC: nothing is sent off the machine, and the
pages are served only on the home network.

## Read

| What | Where | How | Used for |
|---|---|---|---|
| Game log: `output_log.txt` (release) or `Player.log` (Public Beta) | `%USERPROFILE%\AppData\LocalLow\GSPro\GSPro\` | Tailed read-only, every line stored verbatim, resumes from a byte offset | Everything: shots, ball flight, positions, lies, scores, putts, gimmes, round and hole boundaries |
| `currentRound.dat` | same folder | Read-only copy each time GSPro rewrites it | GSPro's own per-shot records: player names, start/end surface, gimme/putt/holed flags |
| `Settings.vgs` | same folder | Read-only copy each time it changes; only the `GameData` scalars are decoded | The round's rotation style and play mode, and each saved profile's name and handicap (`gspro_profiles`). The profiles also hold email addresses, an account ID and a GUID: those are decoded in passing but never returned or stored outside the raw copy, and `tests/scrub.py` blanks them in anything shared |
| `GSPro.db` | same folder | Opened read-only (`mode=ro`), `Round` table only. The round file collector copies four columns (ID, course name, player name, creation time) into `raw_gspro_rounds` | Player 1's name for rounds nothing else names |
| Course files: `.GKD`, `.gspcrse.csv`, `coursedetails.txt` | `C:\GSProV1\Core\GSP\Courses\<course>\` | Read-only; a copy of each version is kept (a course update overwrites the file). The large `.gspcrse` / `.unity3d` bundles are never read, only their size and modified time | Par, handicap index, tee and pin positions, hole outlines for the hole map, and which version of a course a round was played on |
| Open Connect link, launcher to GSPconnect | `127.0.0.1:59002` (loopback) | Optional. Passive packet capture (Npcap loopback adapter); never a second client, never sends anything | Club speed and path from the launch monitor, and GSPro's pre-shot `Code 201` message (club, lie, distance to target) |
| Streamer API (GSPro 4.2.2 and later) | `ws://127.0.0.1:8095` (loopback) | A WebSocket client that only listens: after the handshake it sends nothing but pongs. Every message is stored verbatim in `raw_streamer_events` | The live turn (player, hole, stroke), penalties waiting on relief, the ball-lie slope. See below |
| GSPro's screen | the GSPro monitor | Screen capture, local network only | The TV feed (on demand, GPU-encoded), the wind banner, the UP/RIGHT ball-lie angles where the Streamer API does not give them, the minimap for the iPad remote |

**Never read:** the encrypted `RoundData` / `RoundSettings` tables in `GSPro.db`.
Nothing here attempts to decrypt them; the log carries the same events in the clear.

## Written to GSPro

Nothing is written to GSPro's files, folders or database. GSPro's process is
never attached to, injected into, or patched.

The **iPad remote** (optional) sends keystrokes and mouse clicks to the GSPro
window, exactly as a keyboard and mouse would: hotkeys such as mulligan, aim and
rangefinder, and taps on the on-screen concede buttons.

## The Streamer API messages the parser depends on

`mcp/streamer_project.py` reads these into `streamer_*` tables. Each is one JSON object with `event` and `ts`
(Unix milliseconds); player messages carry `player`, `player_number`, `hole` and `stroke`. This is what was
observed on 4.2.2 and 4.2.4, not a published specification.

| Message | Gives |
|---|---|
| `course_start` | Course, stimp, firmness. Sent again, with its old `ts`, to a client that connects late |
| `player_up` | Whose turn, the surface, distance to the pin, and from 4.2.4 the wind |
| `lie` | The slope under the ball: `lie_angle` (+ up), `lie_roll` (+ right). It can repeat before a shot; the last one counts |
| `shot_sent`, `ball_landed`, `shot_complete` | The strike, the first landing (not for a putt), and the ball at rest or holed |
| `spin_back`, `lip_out` | Marked on the shot |
| `penalty` | `hazard` or `ob` when GSPro asks for relief, `clear` once it is taken |
| `hole_out` | A finished hole: score, par, result |

What apps read from it: the lie slope (`shot_conditions.lie_source`, `live_state`), an open relief menu, and in
bay-rules the live turn and penalties. Scores, shots and history still come from the log. Whenever the stream is
missing, has dropped, or is behind the log, the log and screen answer as before.

## The log lines the parser depends on

`mcp/projector.py` matches these. A change to any of them breaks something.

| Line (abridged) | Gives |
|---|---|
| `Loading Course file ...Courses/<slug>/<slug>.gkd` | A round starting, and its course |
| `DB Round Found: N` | A resumed saved round's ID |
| `ActivePlayer: P currentHole: H strokes: S Previous Score: N` | Whose turn, the hole, the running score (auto-putts included) |
| `LaunchExt Vars: sp .., el .., az .., ts .., sa .., cy .., id ..` | Ball speed, launch angles, spin, carry for each shot |
| `LaunchExt - Putting Mode` | The shot is a putt |
| `Force .. BallSpeed .. descent angle ..` | Bounce physics: the ball's speed at its first landing (not launch speed) |
| `Using Material X` / `magnitude: .. \| material X \|` | First-bounce surface (the second is the only one in the Public Beta) |
| `Roll dist ftX` | Roll, in feet (absent from the Public Beta) |
| `Data for selected player: X .. Y .. Z ..`, `Selecting shot for player: N` | Ball position at rest, and whose ball it is |
| `Logging tdist: .. and ActiveGameGimmieDistance: ..` | Distance to the pin after the shot (metres) and the gimme radius |
| `Ball and Pin on the same surface` | Ball on the green (auto-putt rounds) |
| `<name> Auto putt with N putt @ ..m from hole` | Auto-putts, and the player's name |
| `Hole out !!!`, `Distance to cup = Nmm`, `Cup hit off Center ..` | Holed putts and near misses |
| `Concede New Active Player`, `AllPlayersHoledOut` | Conceded gimmes, end of a hole |
| `Haz entry Point` / `Role in to Hazard`, `Hit_water`, `Single Hazard Hit detected ... Hazard Number N` | Hazards and water |
| `SelectShot Updating teammate score: player N` | Scramble team membership |
| `opt- puttVector (..)`, `TestPuttVector (..)` | Putt reads |
| `SCM_ShotWPPos0: (..) ShotWPPos1: (..) pinPos: (..)` | Hole waypoints and pin |
| `[{"active":...}]` | The hole list at round end: par, tee and pin per hole |
| `[{"ActiveHole":..,"playerName":..,"currentHoleShotNum":..,...}]` | Per-shot JSON; the only record of remote players in an online / SGT round |
| `Round Is Complete`, `End Round Button Click` | End of the round |

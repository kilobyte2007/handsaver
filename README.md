# CoinPoker Hand Saver — always-on Windows edition

Saves CoinPoker hands for **post-session review of your own play** by reading the
plaintext JSON the desktop client already writes to its Electron log. No OCR, no
process-memory reading, no client modification.

> ⚠️ **Keep it to review.** Do not wire this into real-time / in-hand assistance or
> an overlay — that violates CoinPoker's rules and risks an account ban. The
> table auto-reopen feature is convenience automation only (it never makes a
> playing decision for you). Check CoinPoker's current terms before enabling it.

This is the productionised version of the original PoC. It adds:

- **Windows support** — auto-detects `%APPDATA%\CoinPoker\logs\main.log`
  (plus shortcut-based discovery and configurable overrides).
- **PLO and NLH** — both game families are saved. The client's own
  `miniGameTypeId` is used to label the variant (PLO4/PLO5/PLO6, NLH,
  Super Hold'em, Six Plus), with a room-name fallback.
- **Rotation-safe tailing** — reopens the log when electron-log rolls it over.
- **Persistent dedup state** — restarts and crashes never duplicate hands.
- **Resilient supervisor** — restarts worker threads if they die.
- **System tray app** — start/stop, pause, backfill, open folders, toggle
  auto-start, and configure table behaviour from the menu, with a status title.
- **One-click table keeping** — auto-detects the installed client, launches it
  with remote debugging and a dedicated profile, and keeps up to a configurable
  number of tables open in observe mode. The Electron lobby is driven over the
  DevTools Protocol (exact room-name matching, full-list scrolling), with a
  recorded click sequence as fallback.

## Quick start on Windows

### Option A — standalone `.exe` (recommended)

1. Copy this folder to the Windows PC.
2. Double-click **`build.bat`**. It installs Python deps and produces
   `dist\CoinPokerHandSaver.exe` (a single self-contained file).
3. Double-click **`install.bat`**. This registers auto-start at login and
   launches the app hidden in the system tray.

That's it. Hands accumulate in `%USERPROFILE%\coinpoker-handsaver\`.

### Option B — from source

```bat
pip install -r requirements.txt
python main.py show-config     # verify the log path is detected
python main.py backfill        # grab hands already in the log
python main.py run             # tray app (or: python main.py headless)
```

## Configuring it

You do not need to edit any file to use the app. The tray icon has these menus:

```text
Tables ▸ Max open tables ▸ All (uncapped) / 20 / 12 / 8 / 6 / 4 / 2 / Custom…
       ▸ Games ▸ Both / PLO only / NLH only
       ▸ Auto-open on start
       ▸ Reopen closed tables
       ▸ Refresh now
Client ▸ Auto-launch CoinPoker
       ▸ Set executable path…
Log drain ▸ Enable / disable
          ▸ Set endpoint… / Set API token…
          ▸ Send test hand / Replay all saved hands / Queue status
```

Changes are saved immediately to `%APPDATA%\coinpoker-handsaver\config.json`
and take effect on the next check (no restart). Defaults: **20 tables**, **both**
game types, auto-launch on, auto-open on, reopen on. "Custom…" accepts any
number from 0 (uncapped) to 200.

A config file is still created on first run for less common settings:

| Setting | Meaning |
|---|---|
| `log_path` | Explicit path to `main.log`. Leave `null` to auto-detect. |
| `extra_log_paths` | Extra candidate paths to try before auto-detection. |
| `out_dir` / `ndjson_path` | Where hands are written. Defaults to `%USERPROFILE%\coinpoker-handsaver\`. |
| `backfill_on_first_run` | Parse existing log history on first launch (default `true`). |
| `write_per_hand_files` / `write_ndjson` | Output formats. |
| `poll_interval_seconds` | Log poll frequency (default `0.5`). |
| `log_level` | `INFO` (default), `DEBUG`, `WARNING`. |
| `tables.client_path` | CoinPoker executable. Auto-detected from the registry, common install paths and shortcuts when `null`. |
| `tables.max_tables` / `tables.games` | Same as the tray menu. |
| `tables.targets` | Optional explicit room-name patterns; when set, only those rooms are opened. |
| `tables.mode` | `cdp` (default) or `replay` (recorded clicks only). |

Run `main.py show-config` to print the detected log, executable and effective
config. If automatic detection fails, set `log_path` / `client_path` explicitly.

## Sending hands to another app (log drain)

Every **finished** hand can also be POSTed to your own endpoint. Hands flushed
before `game.winnerInfo` (no pots, so no result) are flagged `partial` and kept
locally but never sent. Enable the drain in the tray (**Log drain**) or in config:

```json
"drain": {
  "enabled": true,
  "endpoint": "https://your-app.internal/api/coinpoker-hands",
  "api_token": "replace-me",
  "timeout_seconds": 10,
  "max_attempts": 8
}
```

Hands are spooled to `%APPDATA%\coinpoker-handsaver\drain-queue` before delivery,
so an outage or crash cannot lose them. A worker deletes a spool file on 2xx
**or 409 (already stored)**. Network errors and `429`/`5xx` retry with
exponential backoff; `400`/`422` go straight to `drain-queue\failed\`; `401`/`403`
pause the worker and keep everything queued until the token is fixed. Delivery
is at-least-once — dedupe on the `Idempotency-Key` header / `hand.hand_id`.

**The full endpoint contract, payload example and receiver snippets are in
[`DRAIN_SPEC.md`](DRAIN_SPEC.md).**

```bat
dist\CoinPokerHandSaver.exe drain-status        :: config, queue depth, last error
dist\CoinPokerHandSaver.exe drain-test          :: send one synthetic test hand
dist\CoinPokerHandSaver.exe drain-replay        :: re-enqueue hands.ndjson
```

## How table keeping works

CoinPoker has no table deep link and its built-in restore only covers Unity
crashes, so the app drives the lobby itself.

- **CDP (primary, default).** On launch the app finds the installed client,
  copies your logged-in profile once into
  `%APPDATA%\coinpoker-handsaver\coinpoker-cdp-profile`, and starts it with
  `--remote-debugging-port=9222 --user-data-dir=...`. It walks the whole lobby
  list, opens tables in **observe** mode (no money is ever committed), and
  verifies each open against `main.log`. It derives the currently open tables
  from the client's open/exit log lines, so a closed table is topped up
  automatically. Chromium refuses remote debugging on the default profile,
  which is why a dedicated directory is needed. Only run **one** CoinPoker
  instance at a time — a second one conflicts on the bridge pipe.
- **Record-and-replay (fallback).** A recorded sequence of clicks/scrolls is
  replayed if CDP is unavailable or `mode` is `replay`.

If the copied profile is not signed in, a login window opens: log in once and
the dedicated profile is reused on every subsequent start. To inspect from the
command line:

```bat
dist\CoinPokerHandSaver.exe cdp-status [--rows]
dist\CoinPokerHandSaver.exe open-tables [--games plo|nlh|both] [--limit N]
dist\CoinPokerHandSaver.exe open-tables --room 1822379 --filter PLO
```

Requires the `websockets` package (see `requirements.txt`).

### Record-and-replay setup (fallback)

1. **Record the flow.** Open CoinPoker and the lobby. Run:
   ```bat
   dist\CoinPokerHandSaver.exe record
   ```
   Then click through your normal rejoin flow (e.g. click the lobby window,
   scroll to find the table, click *Rejoin*). Clicks, key presses and scrolls
   are all captured, in order. Press **F10** when done. Steps are saved to
   `%APPDATA%\coinpoker-handsaver\rejoin_sequence.json`.

2. Switch the opener to replay with `"tables": {"mode": "replay"}` in
   `config.json` (the watchdog itself is on by default). `window_title_patterns`
   identifies a table window by title; the defaults cover both PLO and NLH.
   `cooldown_seconds` and `max_rejoins_per_hour` guard against a click loop.

3. Restart the app, or use **Tables ▸ Refresh now** in the tray.

A step can be a raw screen click, a click relative to a window, typing, a key,
a wait, a scroll, or a shell command — see the header of
`coinpoker_handsaver/tables.py` for the format. Recorded scrolls look like
`{"action": "scroll", "x": 800, "y": 400, "clicks": -3}` (negative = down,
positive = up); the mouse is moved to `x`/`y` before scrolling. If the recorded
steps prove fragile, edit `rejoin_sequence.json` by hand — e.g. switch a click
or scroll to `"relative": "window"` with fractional `x`/`y`, or adjust
`"clicks"` to scroll farther when more tables are open.

> The watchdog has a cooldown and an hourly rate limit so a UI mismatch can't
> send your machine into a click loop. If it can't find the window it logs a
> warning and gives up on that attempt.

## Tray menu

- **Pause / resume saving**
- **Enable / disable table keeper**
- **Tables** — max open tables (incl. Custom…), games, auto-open on start,
  reopen closed tables, refresh now
- **Client** — auto-launch CoinPoker, set executable path
- **Backfill now** — parse the current log without restarting
- **Open hands folder** / **Open log**
- **Toggle auto-start at login**
- **Exit** — flushes open hands and saves state before quitting

## Output

```
%USERPROFILE%\coinpoker-handsaver\
  hands\<ROOM>\<handId>.json     one structured file per hand
  hands.ndjson                   append-only stream (one hand per line)
```

Each hand has its `variant` and `game_type` (`PLO` or `NLH`, plus the specific
variant such as `PLO5`), stakes, dealer seat, players + starting stacks, full board, the
street-by-street action sequence, showdown hole cards, side pots with winners,
per-player profit/loss, all-in equities, and a lossless `raw_events` array.

## CLI reference

```
main.py run [--hidden]     tray app (default when no command given)
main.py headless           no tray; for service/Task Scheduler use
main.py backfill           one-shot parse of the current log
main.py drain-status       show log-drain config and queue state
main.py drain-test         send one synthetic hand to the endpoint
main.py drain-replay       re-enqueue hands.ndjson for delivery
main.py record             record a rejoin sequence (F10 to stop)
main.py cdp-status [--rows] check DevTools connection / list lobby tables
main.py open-tables [--games both|plo|nlh] [--limit N]
                           open tables in bulk via CDP (observe mode)
main.py open-tables --room PATTERN [--filter PLO|NLH]
                           open one specific room via CDP
main.py install-autostart
main.py uninstall-autostart
main.py autostart-status
main.py show-config        show paths, detected log and effective config
```

Logs are written to `%APPDATA%\coinpoker-handsaver\handsaver.log` (rotating,
2 MB × 3).

## Notes / limits

- **Game type detection.** PLO/NLH labelling uses the client's
  `miniGameTypeId` when present. Older builds that omit it fall back to parsing
  the room name, which may be less precise (e.g. a "PLO" room that is really
  PLO4). Both PLO and NLH hands are saved either way.
- **Logging could change.** The client logging pipe traffic at info level is
  an implementation detail. A future build could reduce it; if hands stop
  appearing, check `main.log` and the app log.
- **Your own hole cards.** When observing, you get hole cards at showdown.
  When playing, dealt cards appear in the stream too and are preserved in
  `raw_events` for later promotion into the summary.
- **Many tables use memory.** Each open table is a separate Unity process. The
  default caps at 20; "All (uncapped)" opens every listed table, which can be
  heavy. Tables that the client refuses to open are skipped and retried later.
- **One-time login.** If the copied profile is not signed in, the client shows
  its login page and the app waits; logging in once in that window is enough —
  the dedicated profile is then reused.
- **Partial hands.** If the app is killed hard, the last in-progress hand may be
  saved as `partial: true`. Completed hands are unaffected.
- **Auto-start** uses the per-user HKCU Run key — no admin rights required.
- The original macOS `net.personizely.coinpoker-handsaver.plist` and PoC
  `handsaver.py` are kept for reference.

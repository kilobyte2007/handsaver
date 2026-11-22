# Log-drain endpoint specification

The hand saver can mirror every saved hand to an HTTP endpoint. This document
is the contract for the receiving app. Implement this and set the config below;
no other changes are needed on the saver side.

## Configuration

In `%APPDATA%\coinpoker-handsaver\config.json` (Windows) or
`~/.coinpoker-handsaver/config.json` (Mac/Linux):

```json
{
  "drain": {
    "enabled": true,
    "endpoint": "https://your-app.internal/api/coinpoker-hands",
    "api_token": "replace-me",
    "timeout_seconds": 10,
    "max_attempts": 8,
    "queue_dir": null
  }
}
```

| Field | Meaning |
|---|---|
| `enabled` | Master switch. Nothing is sent while `false`. |
| `endpoint` | Full URL to POST to. Must be HTTP(S). |
| `api_token` | Sent verbatim as `Authorization: Bearer <api_token>`. |
| `timeout_seconds` | Per-request timeout (default `10`). |
| `max_attempts` | Retries before a hand is moved to `<queue_dir>/failed/` (default `8`). |
| `queue_dir` | Outbox directory. Defaults to `<app dir>/drain-queue`. |

You can also set `endpoint` and `api_token` from the tray: **Log drain ▸ Set
endpoint… / Set API token… / Enable / disable**. The token is stored only in
`config.json`; it is redacted from `show-config` output and the log file.

## Request

One hand per request.

```http
POST <endpoint> HTTP/1.1
Content-Type: application/json
Authorization: Bearer <api_token>
Idempotency-Key: <hand_id>
X-Hand-Saver-Schema: coinpoker-hand.v1
User-Agent: coinpoker-handsaver/2.0

{ ...envelope... }
```

`Idempotency-Key` is the CoinPoker hand id and equals `event_id` and
`hand.hand_id` in the body. Use it to deduplicate — delivery is **at-least-once**,
so the same hand may arrive more than once (e.g. after `drain-replay` or a
retry whose response was lost).

### Body envelope

```json
{
  "schema": "coinpoker-hand.v1",
  "source": "coinpoker-handsaver",
  "event_id": "182207800157",
  "emitted_at": "2026-11-22T09:41:24.123Z",
  "hand": { ... }
}
```

| Field | Type | Notes |
|---|---|---|
| `schema` | string | Always `coinpoker-hand.v1`. Bump only on a breaking change. |
| `source` | string | Always `coinpoker-handsaver`. |
| `event_id` | string | Stable idempotency key (= `hand.hand_id`). |
| `emitted_at` | string | UTC ISO-8601, millisecond precision, `Z` suffix. Time of *delivery attempt*, not hand time. |
| `hand` | object | The full saved hand record, unchanged from the local `hands.ndjson` line. |

### The `hand` record

| Field | Type | Notes |
|---|---|---|
| `hand_id` | string | Unique hand id. |
| `room` | string | Full room name including the numeric table id. |
| `table_id` | string | Numeric table id. |
| `variant` | string | `PLO`, `PLO4`, `PLO5`, `PLO6`, `NLH`, `6+`, `SH`… |
| `game_type` | string | Family: `PLO` or `NLH`. |
| `partial` | bool | `true` if the hand was flushed before `game.winnerInfo` arrived **or** it has no pots — i.e. it has no result. Partial hands are kept locally but are **never sent to the drain**. |
| `stakes` | object | `{"sb": 0.1, "bb": 0.25, "ante": 0.06}`; may be `{}`. |
| `dealer_seat` | int \| null | Seat id of the dealer button. |
| `started_at` / `ended_at` | string | Client log timestamps, format `YYYY-MM-DD HH:MM:SS:mmm`. |
| `players` | array | `seatId`, `userName`, `userId`, `starting_stack`. |
| `board` | object | `{"FLOP": ["4c","Qd","4h"], "TURN": ["3s"], "RIVER": ["9c"]}`; keys absent if not dealt. |
| `actions` | array | Ordered: `order`, `street`, `seatId`, `userName`, `action`, `amount`, `stack_after`, `ts`. |
| `showdown` | array | Per-player hole cards and exposed info. |
| `pots` | array | Pot objects with `winners` nested. |
| `results` | array | Amount won/lost per player. |
| `equities` | array | Equity data when the client logged it. |
| `raw_events` | array | Original parsed log events. Verbose; ignore if you only need the structured fields. |

A trimmed real example:

```json
{
  "schema": "coinpoker-hand.v1",
  "source": "coinpoker-handsaver",
  "event_id": "182207800157",
  "emitted_at": "2026-11-22T09:41:24.123Z",
  "hand": {
    "hand_id": "182207800157",
    "room": "14R PLO 0.10-0.25 EV-INRIT-ANTE (A) 1822078",
    "variant": "PLO",
    "game_type": "PLO",
    "table_id": "1822078",
    "partial": false,
    "stakes": {"sb": 0.1, "bb": 0.25, "ante": 0.06},
    "dealer_seat": 4,
    "started_at": "2026-11-21 23:08:08:113",
    "ended_at": "2026-11-21 23:09:13:630",
    "players": [
      {"seatId": 2, "userName": "YourHero", "userId": 292400, "starting_stack": 16.38}
    ],
    "board": {"FLOP": ["4c","Qd","4h"], "TURN": ["3s"], "RIVER": ["9c"]},
    "actions": [
      {"order": 0, "street": "PREFLOP", "seatId": 2, "userName": "YourHero",
       "action": "Ante", "amount": 0.06, "stack_after": 16.32,
       "ts": "2026-11-21 23:08:08:142"}
    ],
    "showdown": [],
    "pots": [
      {"potId": 1, "amount": 0.12, "after_rake": 0.10,
       "winners": [{"potId": 1, "userName": "YourHero",
                    "won_from_pot": 0.10, "actual_win": 0.10}]}
    ],
    "results": [],
    "equities": [],
    "raw_events": []
  }
}
```

## Response contract

- Return **any 2xx** (recommended `200` or `204`) once the hand is durably
  stored on your side. The saver deletes the spool file on 2xx.
- Return `409 Conflict` for a hand you have already stored. This is treated as
  **success** — the spool file is deleted, no retries. Use this for idempotent
  upserts and for `drain-replay`.
- `400` and `422` are treated as **permanent**: the hand is moved straight to
  `<queue_dir>/failed/` without burning retries. These mean a malformed request
  or a hand your schema rejects.
- `401`/`403` mean a bad token: the worker **pauses** and keeps every queued
  file, so nothing is lost. Fix the token in the tray (**Log drain ▸ Set API
  token…**) or in config and restart the app; delivery resumes automatically.
  `drain-status` shows `"paused": true` while this state is active.
- `429` and `5xx` (and network errors) are retried with exponential backoff
  (1, 2, 4, 8 … max 60 seconds). After `max_attempts` the spool file moves to
  `<queue_dir>/failed/` and a clear error is logged.
- Keep the response body small; it is ignored. Return promptly — the request
  timeout is 10 seconds by default.

## Delivery guarantees

- **At-least-once**, dedupe on `Idempotency-Key` / `hand.hand_id`.
- **Only finished hands are sent.** A record with `partial: true` (flush before
  `game.winnerInfo`, or no pots) stays in the local files but is never queued —
  so your endpoint will not see 422s for incomplete hands.
- Hands are written to the outbox before delivery, so a crash, client restart
  or network outage cannot lose them. The worker resumes the outbox on start.
- Best-effort ordering by save time on the happy path. A failing hand is
  retried in the background without blocking later hands.
- The local `hands.ndjson` and per-hand JSON files are always written first and
  are independent of the drain. A drain failure never blocks saving.

## Testing and recovery

```bat
dist\CoinPokerHandSaver.exe drain-status       :: config, queue depth, last error
dist\CoinPokerHandSaver.exe drain-test         :: send one synthetic hand ("test": true)
dist\CoinPokerHandSaver.exe drain-replay       :: re-enqueue finished hands in hands.ndjson
```

`drain-test` sends a record with `"test": true` and `hand_id` starting with
`drain-test-`; you can filter those out. `drain-replay` skips partial hands and
is safe to run repeatedly because duplicates come back as 409.

## Minimal receiver examples

Python (Flask):

```python
from flask import Flask, request, jsonify

app = Flask(__name__)

@app.post("/api/coinpoker-hands")
def receive():
    if request.headers.get("Authorization") != "Bearer " + TOKEN:
        return jsonify(error="unauthorized"), 401
    env = request.get_json()
    if env.get("schema") != "coinpoker-hand.v1":
        return jsonify(error="bad schema"), 400
    hand = env["hand"]
    upsert_by_hand_id(hand["hand_id"], hand)   # your storage, idempotent
    return "", 204
```

Node (Express):

```js
app.post('/api/coinpoker-hands', (req, res) => {
  if (req.headers.authorization !== `Bearer ${TOKEN}`) return res.sendStatus(401);
  const env = req.body;
  if (env.schema !== 'coinpoker-hand.v1') return res.sendStatus(400);
  upsertByHandId(env.hand.hand_id, env.hand); // idempotent
  res.sendStatus(204);
});
```

## Security notes

- Use HTTPS; the bearer token and full hand history are sensitive.
- Keep `config.json` out of version control and restrict its file permissions.
- Validate `schema`, `source` and the token on every request. Ignore unknown
  fields so future record additions stay compatible.

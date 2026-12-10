"""Durable HTTP drain for saved hands.

Every saved hand is spooled to disk *before* delivery, so a network outage or a
crash cannot lose it.  A background worker POSTs spooled hands to the configured
endpoint with a Bearer token, retries with exponential backoff, and removes a
spool file only after a 2xx response.

See ``DRAIN_SPEC.md`` for the exact endpoint contract.
"""
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .config import app_dir
from .hands import rebuild_record
from .storage import ndjson_files, open_ndjson

SCHEMA = "coinpoker-hand.v1"
USER_AGENT = "coinpoker-handsaver/" + __version__
NAME_RE = re.compile(r"^(?P<ts>\d+)-(?P<id>.+?)\.json(?:\.(?P<attempt>\d+))?$")

# Bad request/hand: quarantined immediately instead of burning all retries.
# 401/403 are handled separately: they pause the worker without losing files.
NON_RETRYABLE_STATUSES = {400, 422}


@dataclass
class PostResult:
    ok: bool
    detail: str
    retryable: bool = True   # False -> quarantine now, don't burn retries
    pause: bool = False      # True -> stop the worker until the token is fixed


def _safe(name):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "hand")).strip("_")[:80]


class Drain:
    """At-least-once delivery of saved hands to an HTTP endpoint."""

    def __init__(self, config, logger):
        self.config = config
        self.cfg = config.drain
        self.log = logger
        self.queue_dir = Path(os.path.expandvars(os.path.expanduser(
            self.cfg.queue_dir or str(app_dir() / "drain-queue"))))
        self.failed_dir = self.queue_dir / "failed"
        self._wake = threading.Event()
        self._stop = threading.Event()
        self.thread = None
        self.sent = 0
        self.failed_attempts = 0
        self.last_error = None
        self.last_sent_at = None
        self.paused = False
        self.lock = threading.RLock()

    @property
    def enabled(self):
        return bool(self.cfg.enabled)

    # -- payload ------------------------------------------------------------
    def envelope(self, rec):
        """Wrap a hand record in the versioned drain envelope."""
        return {
            "schema": SCHEMA,
            "source": "coinpoker-handsaver",
            "event_id": str(rec.get("hand_id") or ""),
            "emitted_at": datetime.now(timezone.utc)
                .isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "hand": rec,
        }

    # -- spooling -----------------------------------------------------------
    def enqueue(self, rec):
        """Write a finished hand to the durable outbox.

        Returns its spool path, or None for an incomplete hand. Partial hands
        have no result yet and would only be rejected by the receiver; they
        remain in the local ndjson/per-hand files for review.
        """
        # ``partial`` covers new records; the pots check also catches older
        # records written before partial was based on the presence of a result.
        if rec.get("partial") or not rec.get("pots"):
            return None
        hand_id = str(rec.get("hand_id") or "unknown")
        name = "{}-{}.json".format(time.time_ns(), _safe(hand_id))
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.queue_dir),
                                   prefix=".drain-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.envelope(rec), f, ensure_ascii=False)
            path = self.queue_dir / name
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self._wake.set()
        return path

    def _pending_files(self):
        if not self.queue_dir.exists():
            return []
        out = []
        for p in self.queue_dir.iterdir():
            if p.is_file() and NAME_RE.match(p.name):
                out.append(p)
        out.sort(key=lambda p: (int(NAME_RE.match(p.name).group("ts")), p.name))
        return out

    def _quarantine(self, path):
        self.failed_dir.mkdir(parents=True, exist_ok=True)
        target = self.failed_dir / path.name
        try:
            os.replace(str(path), str(target))
        except OSError:
            try:
                path.unlink()
            except OSError:
                pass

    # -- delivery -----------------------------------------------------------
    def _post(self, payload):
        """POST one envelope and classify the outcome for the worker."""
        headers = {
            "Content-Type": "application/json",
            "X-Hand-Saver-Schema": SCHEMA,
            "Idempotency-Key": str(payload.get("event_id") or ""),
            "User-Agent": USER_AGENT,
        }
        if self.cfg.api_token:
            headers["Authorization"] = "Bearer {}".format(self.cfg.api_token)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(str(self.cfg.endpoint), data=data,
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(
                    req, timeout=float(self.cfg.timeout_seconds or 10)) as resp:
                status = int(getattr(resp, "status", None) or resp.getcode())
                if 200 <= status < 300:
                    return PostResult(True, "HTTP {}".format(status))
                return self._http_result(status)
        except urllib.error.HTTPError as e:
            code = e.code
            try:
                e.close()  # HTTPError is also a file-like response
            except Exception:
                pass
            return self._http_result(code)
        except Exception as e:
            return PostResult(False, "{}: {}".format(type(e).__name__, e))

    @staticmethod
    def _http_result(status):
        """Map an HTTP status to a retry/quarantine/pause decision."""
        detail = "HTTP {}".format(status)
        if status == 409:
            # "Already stored" is a successfully delivered hand.
            return PostResult(True, "HTTP 409 (duplicate)", retryable=False)
        if status in (401, 403):
            # Bad token: hold everything in the queue until it is fixed.
            return PostResult(False, detail + " (bad token)", pause=True)
        if status in NON_RETRYABLE_STATUSES:
            # Malformed request/hand: retrying cannot help.
            return PostResult(False, detail + " (permanent)", retryable=False)
        return PostResult(False, detail)

    def send_test(self):
        """Synchronously POST a synthetic hand; returns (accepted, detail)."""
        if not self.cfg.endpoint:
            return False, "endpoint is not configured"
        rec = {
            "hand_id": "drain-test-{}".format(int(time.time())),
            "room": "drain-test",
            "table_id": "test",
            "variant": "TEST",
            "game_type": "PLO",
            "partial": False,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "ended_at": datetime.now(timezone.utc).isoformat(),
            "players": [],
            "board": {},
            "actions": [],
            "showdown": [],
            "pots": [],
            "results": [],
            "equities": [],
            "raw_events": [],
            "test": True,
        }
        result = self._post(self.envelope(rec))
        return result.ok, result.detail

    # -- worker -------------------------------------------------------------
    def start(self):
        if not self.cfg.enabled:
            return False
        if not self.cfg.endpoint:
            self.log.warning("log drain enabled but endpoint is not set")
            return False
        if self.thread and self.thread.is_alive():
            self.resume()
            return True
        self._stop.clear()
        self.paused = False
        self.thread = threading.Thread(target=self._run, name="hand-drain",
                                       daemon=True)
        self.thread.start()
        self.log.info("log drain started -> %s", self.cfg.endpoint)
        return True

    def stop(self):
        self._stop.set()
        self._wake.set()

    def resume(self):
        """Clear a token-rejection pause (call after fixing the token)."""
        if self.paused:
            self.paused = False
            self.last_error = None
            self.log.info("log drain resumed; %d hand(s) still queued",
                          len(self._pending_files()))
        self._wake.set()

    def set_enabled(self, enabled):
        self.cfg.enabled = bool(enabled)
        if enabled:
            return self.start()
        self.stop()
        return False

    def _run(self):
        while not self._stop.is_set():
            try:
                self._process()
            except Exception as e:
                self.last_error = str(e)
                self.log.error("drain worker error: %s", e)
            self._wake.wait(2)
            self._wake.clear()

    def _process(self):
        if self.paused or not self.cfg.endpoint:
            return  # keep every queued file until the token/URL is fixed
        max_attempts = max(1, int(self.cfg.max_attempts or 8))
        for path in self._pending_files():
            if self._stop.is_set() or self.paused:
                return
            m = NAME_RE.match(path.name)
            attempt = int(m.group("attempt") or 0)
            backoff = min(2 ** attempt, 60) if attempt else 0
            if attempt and time.time() - path.stat().st_mtime < backoff:
                continue
            try:
                with path.open(encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception as e:
                self.log.error("drain: bad spool file %s: %s", path.name, e)
                self._quarantine(path)
                continue
            result = self._post(payload)
            if result.ok:
                path.unlink()
                with self.lock:
                    self.sent += 1
                    self.last_sent_at = time.time()
                    self.last_error = None
                self.log.debug("drain sent hand %s (%s)",
                               payload.get("event_id"), result.detail)
                continue
            with self.lock:
                self.failed_attempts += 1
                self.last_error = result.detail
            if result.pause:
                self.paused = True
                self.log.error(
                    "log drain PAUSED: %s. Fix the API token in config/tray "
                    "(or restart); all %d queued hand(s) are kept.",
                    result.detail, len(self._pending_files()))
                return
            self.log.warning("drain attempt %d/%d failed for %s: %s",
                             attempt + 1, max_attempts, path.name, result.detail)
            if not result.retryable or attempt + 1 >= max_attempts:
                reason = "permanent error" if not result.retryable else "max attempts"
                self._quarantine(path)
                self.log.error("drain gave up on %s (%s); see %s", path.name,
                               reason, self.failed_dir)
            else:
                retried = path.with_name(
                    "{}.{}".format(path.name, attempt + 1))
                os.replace(str(path), str(retried))
                os.utime(str(retried), None)  # restart the backoff clock

    # -- recovery -----------------------------------------------------------
    def replay_from_ndjson(self, path):
        """Re-enqueue finished hands from an ndjson file.

        Partial hands are skipped (no result, receiver would reject them).
        Dedup on the server makes replaying repeatedly safe.
        """
        count = 0
        skipped = 0
        with open_ndjson(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("hand_id") is None:
                    continue
                try:
                    # Re-parse with the current parser so hands saved by an
                    # older version go out corrected.
                    rec = rebuild_record(rec)
                except Exception as e:
                    self.log.warning("drain: could not rebuild hand %s: %s",
                                     rec.get("hand_id"), e)
                if self.enqueue(rec):
                    count += 1
                else:
                    skipped += 1
        self.log.info("drain: re-enqueued %d hands from %s (%d partial skipped)",
                      count, path, skipped)
        return count

    def replay_all(self, base):
        """Replay every ndjson file (legacy, daily and gzipped) for `base`."""
        total = 0
        for path in ndjson_files(base):
            total += self.replay_from_ndjson(path)
        return total

    def stats(self):
        failed_files = len(list(self.failed_dir.glob("*"))) \
            if self.failed_dir.exists() else 0
        return {
            "enabled": self.enabled,
            "endpoint": self.cfg.endpoint,
            "queue_dir": str(self.queue_dir),
            "pending": len(self._pending_files()),
            "quarantined": failed_files,
            "sent": self.sent,
            "failed_attempts": self.failed_attempts,
            "paused": self.paused,
            "worker_alive": bool(self.thread and self.thread.is_alive()),
            "last_sent_at": self.last_sent_at,
            "last_error": self.last_error,
        }

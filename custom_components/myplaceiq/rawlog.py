"""Optional passive raw-message logger for MyPlaceIQ (Phase 1 protocol capture).

When enabled in the integration options ("raw_message_log"), every message the
integration exchanges with the hub is appended to /config/myplaceiq_log.jsonl:

  - src "listener", dir "in":  unsolicited pushes on the persistent listener socket
  - src "poll",     dir "out"/"in": GetFullDataEvent request and its reply
  - src "command",  dir "out": every command the integration sends

It also maintains /config/myplaceiq_log_summary.json: one entry per distinct
(src, dir, __type list, key set), with a count and first/last timestamps, so new
message shapes stand out.

This module never sends anything to the hub. All file IO happens on a single
background thread fed by a queue, so the event loop is never blocked and records
stay in order. Any failure is logged and swallowed: logging must never break the
integration.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from datetime import datetime

logger = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024   # rotate the jsonl at ~20 MB
BACKUP_COUNT = 2               # keep myplaceiq_log.jsonl.1 and .2
SUMMARY_FLUSH_S = 5.0          # write the summary at most every 5 s

# Top-level state maps keyed by device id; their record fields are summarised
# as "<map>.*.<field>" so the key set doesn't change with every id.
_ID_MAPS = {
    "aircons", "zones", "motors", "temperatureSensors", "occupancySensors",
    "lights", "blinds", "garageDoors", "garageSensors", "hotWaterSystems",
    "cameras", "things", "energyGateways", "rooms", "actionSummaries",
    "servicingReminders",
}


def _parse(raw):
    """Return (envelope dict, body) with a JSON-string body decoded."""
    env = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if not isinstance(env, dict):
        return {"_raw": env}, None
    env = dict(env)
    body = env.get("body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
            env["body"] = body
        except json.JSONDecodeError:
            pass
    return env, body


def _types(body) -> list[str]:
    """__type values carried by a body: commands/events lists, or the body itself."""
    if not isinstance(body, dict):
        return ["<non-dict>"]
    found = []
    for list_key in ("commands", "events"):
        items = body.get(list_key)
        if isinstance(items, list):
            found += [str(i.get("__type")) for i in items if isinstance(i, dict)]
    if "__type" in body:
        found.append(str(body["__type"]))
    return found or ["<state>"]


def _keyset(body) -> list[str]:
    """Stable key paths describing the body's shape (ids replaced by '*')."""
    if not isinstance(body, dict):
        return []
    paths = set()
    for key, val in body.items():
        if key in ("commands", "events") and isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    t = item.get("__type", "?")
                    paths.update(f"{key}[{t}].{f}" for f in item)
        elif key in _ID_MAPS and isinstance(val, dict):
            paths.add(key)
            for rec in val.values():
                if isinstance(rec, dict):
                    paths.update(f"{key}.*.{f}" for f in rec)
        elif isinstance(val, dict):
            paths.add(key)
            paths.update(f"{key}.{f}" for f in val)
        else:
            paths.add(key)
    return sorted(paths)


class RawMessageLog:
    """Queue-fed background writer for raw hub traffic."""

    def __init__(self, log_path: str, summary_path: str) -> None:
        self._log_path = log_path
        self._summary_path = summary_path
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._summary: dict[str, dict] = {}
        self._summary_dirty = False
        self._last_flush = 0.0
        self._thread = threading.Thread(
            target=self._run, name="myplaceiq-rawlog", daemon=True)
        self._thread.start()
        logger.info("MyPlaceIQ raw message log enabled: %s", log_path)

    # ---- called from the event loop (cheap, non-blocking) ----
    def record(self, src: str, direction: str, raw) -> None:
        """Queue one message. raw is the wire string or an already-built dict."""
        try:
            self._queue.put((time.time(), src, direction, raw))
        except Exception:  # pylint: disable=broad-exception-caught
            pass

    def stop(self) -> None:
        """Flush and stop the writer thread (called on unload)."""
        self._queue.put(None)

    # ---- writer thread ----
    def _load_summary(self) -> None:
        try:
            with open(self._summary_path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._summary = {e["signature"]: e for e in data.get("entries", [])}
        except (OSError, ValueError, KeyError, TypeError):
            self._summary = {}

    def _run(self) -> None:
        self._load_summary()  # file IO stays on this thread, never the event loop
        while True:
            try:
                item = self._queue.get(timeout=SUMMARY_FLUSH_S)
            except queue.Empty:
                item = False
            if item is None:
                self._flush_summary(force=True)
                logger.info("MyPlaceIQ raw message log stopped")
                return
            if item:
                try:
                    self._write(*item)
                except Exception as err:  # pylint: disable=broad-exception-caught
                    logger.warning("MyPlaceIQ raw log write failed: %s", err)
            self._flush_summary()

    def _write(self, ts: float, src: str, direction: str, raw) -> None:
        try:
            env, body = _parse(raw)
        except (ValueError, TypeError):
            env, body = {"_unparsed": raw if isinstance(raw, str) else repr(raw)}, None
        types = _types(body)
        keys = _keyset(body)
        iso = datetime.fromtimestamp(ts).astimezone().isoformat(timespec="milliseconds")
        line = json.dumps({
            "ts": iso, "ms": int(ts * 1000), "src": src, "dir": direction,
            "types": types, "env": env,
        }, separators=(",", ":"), default=str)
        self._rotate_if_needed(len(line) + 1)
        with open(self._log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

        sig = f"{src}|{direction}|{','.join(types)}|{'/'.join(keys)}"
        entry = self._summary.get(sig)
        if entry is None:
            entry = self._summary[sig] = {
                "signature": sig, "src": src, "dir": direction, "types": types,
                "keys": keys, "count": 0, "first": iso,
            }
            logger.info("MyPlaceIQ raw log: new message shape %s %s %s", src, direction, types)
        entry["count"] += 1
        entry["last"] = iso
        self._summary_dirty = True

    def _rotate_if_needed(self, incoming: int) -> None:
        try:
            size = os.path.getsize(self._log_path)
        except OSError:
            return
        if size + incoming <= MAX_BYTES:
            return
        for i in range(BACKUP_COUNT, 0, -1):
            src = self._log_path if i == 1 else f"{self._log_path}.{i - 1}"
            if os.path.exists(src):
                os.replace(src, f"{self._log_path}.{i}")

    def _flush_summary(self, force: bool = False) -> None:
        if not self._summary_dirty:
            return
        now = time.monotonic()
        if not force and now - self._last_flush < SUMMARY_FLUSH_S:
            return
        entries = sorted(self._summary.values(), key=lambda e: (e["src"], e["dir"], e["first"]))
        tmp = self._summary_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"updated": datetime.now().astimezone().isoformat(timespec="seconds"),
                           "entries": entries}, fh, indent=1)
            os.replace(tmp, self._summary_path)
            self._summary_dirty = False
            self._last_flush = now
        except OSError as err:
            logger.warning("MyPlaceIQ raw log summary write failed: %s", err)

#!/usr/bin/env python3
"""Record eligible check outcomes in personal, checkout-local state."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from uuid import uuid4

from lessons_archive import FORMAT_REL, KEY_RE, _json, _utc, replace_bytes, utc_now

SCHEMA_VERSION = 1
SOURCES = ("hook", "test", "ci", "code")
OUTCOMES = ("blocked", "warned", "clear")
MODES = ("work", "verification")
VERIFY_ENV = "LESSONS_LOOP_VERIFY"
RETENTION_DAYS = 90
MAX_EVENT_BYTES = 512
EVENT_FIELDS = {"schema_version", "event_id", "rule_key", "at", "source", "outcome", "mode"}
SEGMENT = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})\.jsonl")
EVENT_ID = re.compile(r"[0-9a-f]{32}")


def project_root():
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if project:
        return Path(project).resolve()
    for parent in Path(__file__).resolve().parents:
        if (parent / FORMAT_REL).is_file() or (parent / ".git").exists():
            return parent
    return Path.cwd().resolve()


def _location(root):
    root = Path(root).resolve()
    state = Path(os.environ.get("XDG_STATE_HOME") or "")
    if not state.is_absolute():
        state = Path.home() / ".local" / "state"
    state = state.resolve()
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
    directory = state / "lessons-loop" / key
    if (state.is_relative_to(root) or directory.resolve().is_relative_to(root)
            or (directory / "catches").resolve().is_relative_to(root)
            or (directory / "config.json").resolve().is_relative_to(root)):
        raise ValueError("catch state must be outside the checkout")
    return state, directory


def config_path(root=None):
    _, directory = _location(project_root() if root is None else root)
    return directory / "config.json"


def _private(info, kind):
    return kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _directories(root, *, create=False, catches=False):
    base, directory = _location(project_root() if root is None else root)
    if create:
        base.mkdir(parents=True, exist_ok=True)
    paths = [directory.parent, directory]
    if catches:
        paths.append(directory / "catches")
    for path in paths:
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        if not _private(path.lstat(), stat.S_ISDIR):
            raise OSError("catch state directories must be private")
    return paths[-1]


def _open_private(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not _private(os.fstat(fd), stat.S_ISREG):
            raise OSError("catch state files must be private regular files")
        return fd
    except OSError:
        os.close(fd)
        raise


def _configured(root=None):
    try:
        path = _directories(root) / "config.json"
        with os.fdopen(_open_private(path, os.O_RDONLY), encoding="utf-8") as handle:
            raw = handle.read(4097)
        if len(raw) > 4096:
            raise ValueError("catch config is too large")
        config = _json(raw)
        if not isinstance(config, dict) or type(config.get("catches")) is not bool:
            raise ValueError("catch config requires a boolean catches field")
        return config["catches"]
    except FileNotFoundError:
        return False


def enabled(root=None):
    try:
        return _configured(root)
    except Exception:
        return False


def _retention_start(today):
    return today - timedelta(days=RETENTION_DAYS - 1)


def _segment_day(path):
    match = SEGMENT.fullmatch(path.name)
    if match:
        try:
            return date.fromisoformat(match[1])
        except ValueError:
            pass
    return None


def _prune(directory, today):
    cutoff = _retention_start(today)
    for path in directory.iterdir():
        day = _segment_day(path)
        if day is not None and day < cutoff and _private(path.lstat(), stat.S_ISREG):
            path.unlink(missing_ok=True)


def record(rule_key, outcome, source, mode="work", *, root=None):
    """Return whether an outcome was recorded. Call only when the check was eligible."""
    try:
        if (not isinstance(rule_key, str) or not KEY_RE.fullmatch(rule_key) or
                outcome not in OUTCOMES or source not in SOURCES or mode not in MODES or not enabled(root)):
            return False
        if os.environ.get(VERIFY_ENV) == "1":
            mode = "verification"
        now = utc_now()
        event = {"schema_version": SCHEMA_VERSION, "event_id": uuid4().hex, "at": now,
                 "rule_key": rule_key, "outcome": outcome, "source": source, "mode": mode}
        line = (json.dumps(event, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        if len(line) > MAX_EVENT_BYTES:
            return False
        directory = _directories(root, create=True, catches=True)
        path = directory / (now[:10] + ".jsonl")
        flags = os.O_WRONLY | os.O_APPEND
        try:
            fd = _open_private(path, flags | os.O_CREAT | os.O_EXCL)
            new_day = True
        except FileExistsError:
            fd = _open_private(path, flags)
            new_day = False
        try:
            written = os.write(fd, line)
        finally:
            os.close(fd)
        if new_day:
            try:
                _prune(directory, date.fromisoformat(now[:10]))
            except OSError:
                pass
        return written == len(line)
    except Exception:
        return False


def _read_event(line, day):
    if len(line) > MAX_EVENT_BYTES or not line.endswith(b"\n"):
        raise ValueError("truncated or oversized event")
    event = _json(line.decode("utf-8"))
    if (not isinstance(event, dict) or event.keys() != EVENT_FIELDS or
            type(event["schema_version"]) is not int or event["schema_version"] != SCHEMA_VERSION or
            not isinstance(event["event_id"], str) or not EVENT_ID.fullmatch(event["event_id"]) or
            not isinstance(event["rule_key"], str) or not KEY_RE.fullmatch(event["rule_key"]) or
            event["outcome"] not in OUTCOMES or event["source"] not in SOURCES or event["mode"] not in MODES):
        raise ValueError("invalid event fields")
    instant = _utc(event["at"], "event time")
    if instant.date() != day:
        raise ValueError("event time falls outside its daily segment")
    return event, instant


def read_events(root=None):
    """Return retained observations and the number of segments with read or format errors."""
    now = datetime.now(timezone.utc)
    cutoff = _retention_start(now.date())
    try:
        paths = sorted(_directories(root, catches=True).iterdir())
    except FileNotFoundError:
        return [], 0
    except Exception:
        return [], 1
    seen = {}
    invalid = 0
    for path in paths:
        day = _segment_day(path)
        if day is None or not cutoff <= day <= now.date():
            continue
        bad_segment = False
        try:
            with os.fdopen(_open_private(path, os.O_RDONLY), "rb") as handle:
                for line in handle:
                    try:
                        event, instant = _read_event(line, day)
                    except (ValueError, RecursionError):
                        bad_segment = True
                        continue
                    if instant <= now:
                        previous = seen.setdefault(event["event_id"], event)
                        bad_segment |= previous != event
        except OSError:
            bad_segment = True
        invalid += bad_segment
    return list(seen.values()), invalid


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--enable", action="store_true", help="enable catch logging for this checkout")
    action.add_argument("--disable", action="store_true", help="disable future recording for this checkout")
    action.add_argument("--config-path", action="store_true", help="show the personal config path")
    args = parser.parse_args(argv)
    try:
        path = config_path()
        if args.config_path:
            print(path)
            return 0
        if args.enable or args.disable:
            _directories(None, create=True)
            if os.path.lexists(path):
                os.close(_open_private(path, os.O_RDONLY))
            replace_bytes(path, (json.dumps({"catches": args.enable}) + "\n").encode("utf-8"))
        print(f"Catch logging {'enabled' if _configured() else 'disabled'} for this checkout")
        print(f"Personal config at {path}")
        if not args.enable and not args.disable:
            _, invalid = read_events()
            if invalid:
                print(f"{invalid} catch segment(s) could not be read completely")
        return 0
    except (OSError, ValueError, RuntimeError, AttributeError) as exc:
        print(f"lessons_catch: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

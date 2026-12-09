"""Kiro Crew session source: turns Crew's own session archive into pet events.

Kiro Crew runs on the same agent core as Kiro, so every Crew session leaves
``~/.kiro/sessions/<workspace>/<sess_id>/{session.json,messages.jsonl}`` with
``turn_start`` / ``turn_end`` markers. Crew writes nothing to the Kiro extension
log the pet tails, so those markers are the only live signal. Read-only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import glob
import json
import logging
import os
import time
from pathlib import Path

from .config import CREW_HOME, KIRO_SESSION_ARCHIVE_DIR
from .events import EventType, LogEvent

CREW_WORKSPACE_LABEL = "Kiro Crew"
CREW_URL_SCHEME = "kirocrew://"
_TURN_START = "turn_start"
_TURN_END = "turn_end"
_MARKERS = (_TURN_START.encode(), _TURN_END.encode())
_MAX_BACKSCAN = 96 * 1024 * 1024
# A turn the archive still shows as open but that has not been written to for
# this long is treated as abandoned (Crew crashed or was killed).
_OPEN_TURN_MAX_QUIET = 20 * 60.0
_HEARTBEAT_INTERVAL = 30.0


@dataclass(frozen=True)
class _Marker:
    kind: str
    stop_reason: str
    timestamp: float
    execution_id: str


@dataclass
class _Entry:
    sid: str
    messages: Path
    session_json: Path
    bootstrapped: bool
    fingerprint: tuple[int, int] | None = None
    marker: _Marker | None = None
    seen: bool = False
    last_emit: float = 0.0
    model: str = ""
    mode: str = ""
    title: str = ""
    scan_pos: int = 0


def _parse_ts(value: str) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _read_json(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_crew_meta(meta: dict) -> bool:
    if str(meta.get("agentMode") or "").startswith("kirocrew"):
        return True
    crew_root = str(CREW_HOME)
    for key in ("workspacePaths", "rootPaths"):
        for path in meta.get(key) or []:
            if str(path).startswith(crew_root):
                return True
    return False


class CrewSessionMap:
    """Maps a Crew session id to the dashboard key that kirocrew:// links use."""

    def __init__(self, crew_home: Path = CREW_HOME) -> None:
        self.crew_home = Path(crew_home)
        self._stamp: tuple[int, int] | None = None
        self._by_sid: dict[str, str] = {}
        self._titles_stamp: dict[str, tuple[int, int]] = {}
        self._titles: dict[str, str] = {}

    def _load(self) -> None:
        path = self.crew_home / "session_map.json"
        try:
            st = path.stat()
        except OSError:
            return
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        by_sid: dict[str, str] = {}
        for map_key, value in _read_json(path).items():
            sid = str((value or {}).get("sid") or "") if isinstance(value, dict) else ""
            if sid:
                by_sid[sid] = str(map_key)
        self._by_sid = by_sid

    def map_key(self, sid: str) -> str:
        self._load()
        return self._by_sid.get(sid, "")

    def url_for(self, sid: str) -> str:
        key = self.map_key(sid)
        if not key:
            return ""
        return f"{CREW_URL_SCHEME}chat?sid={key.split(':', 1)[-1]}"

    def title_for(self, sid: str) -> str:
        """Title shown in the Crew UI: first line of the dashboard transcript."""
        key = self.map_key(sid)
        if not key:
            return ""
        path = self.crew_home / "sessions" / (key.replace(":", "_") + ".jsonl")
        try:
            st = path.stat()
        except OSError:
            return self._titles.get(sid, "")
        stamp = (st.st_mtime_ns, st.st_size)
        if self._titles_stamp.get(sid) == stamp:
            return self._titles.get(sid, "")
        self._titles_stamp[sid] = stamp
        try:
            with open(path, "r", encoding="utf-8") as handle:
                meta = json.loads(handle.readline() or "{}")
            title = " ".join(str(meta.get("title") or "").split())
        except (OSError, ValueError, AttributeError):
            title = ""
        if title:
            self._titles[sid] = title
        return self._titles.get(sid, "")


class CrewSessionWatcher:
    def __init__(
        self,
        archive_dir: str | Path | None = None,
        crew_home: str | Path | None = None,
        logger: logging.Logger | None = None,
        max_age: float = 24 * 3600.0,
        bootstrap_max_age: float = 30 * 60.0,
    ) -> None:
        self.archive_dir = Path(archive_dir or KIRO_SESSION_ARCHIVE_DIR).expanduser()
        self.logger = logger or logging.getLogger(__name__)
        self.max_age = max_age
        self.bootstrap_max_age = bootstrap_max_age
        self.map = CrewSessionMap(Path(crew_home or CREW_HOME))
        self._entries: dict[str, _Entry] = {}
        self._not_crew: set[str] = set()
        self._discovered_once = False

    @property
    def count(self) -> int:
        return len(self._entries)

    def titles(self) -> dict[str, str]:
        return {sid: e.title for sid, e in self._entries.items() if e.title}

    # -- discovery ---------------------------------------------------------
    def discover(self) -> None:
        """Find Crew sessions with recent activity. Cheap: stats only, plus one
        JSON read per never-seen session."""
        now = time.time()
        try:
            paths = glob.glob(str(self.archive_dir / "*" / "sess_*" / "messages.jsonl"))
        except OSError:
            return
        alive: set[str] = set()
        for raw in paths:
            messages = Path(raw)
            sid = messages.parent.name
            if sid in self._not_crew:
                continue
            try:
                mtime = messages.stat().st_mtime
            except OSError:
                continue
            if now - mtime > self.max_age:
                continue
            alive.add(sid)
            if sid in self._entries:
                continue
            session_json = messages.parent / "session.json"
            meta = _read_json(session_json)
            if not meta:
                continue  # session.json may not be written yet; retry next scan
            if not _is_crew_meta(meta):
                self._not_crew.add(sid)
                continue
            self._entries[sid] = _Entry(
                sid=sid,
                messages=messages,
                session_json=session_json,
                bootstrapped=not self._discovered_once,
                model=str(meta.get("modelId") or ""),
                mode=str(meta.get("agentMode") or ""),
                title=" ".join(str(meta.get("title") or "").split()),
            )
        for sid in set(self._entries) - alive:
            self._entries.pop(sid, None)
        for entry in self._entries.values():
            title = self.map.title_for(entry.sid)
            if title:
                entry.title = title
        self._discovered_once = True

    # -- polling -----------------------------------------------------------
    def poll(self) -> list[tuple[LogEvent, bool]]:
        """Return ``(event, notify)`` pairs for state changes since last poll."""
        out: list[tuple[LogEvent, bool]] = []
        now = time.time()
        for entry in list(self._entries.values()):
            try:
                st = entry.messages.stat()
            except OSError:
                continue
            fingerprint = (st.st_mtime_ns, st.st_size)
            changed = fingerprint != entry.fingerprint
            if changed:
                entry.fingerprint = fingerprint
                marker = self._marker_for(entry, st.st_size)
            else:
                marker = entry.marker
            out.extend(self._transition(entry, marker, st.st_mtime, changed, now))
            entry.marker = marker
            entry.seen = True
        return out

    def _event(self, entry: _Entry, kind: EventType, ts: float, detail: str = "",
               execution_id: str = "") -> LogEvent:
        return LogEvent(
            kind,
            ts or time.time(),
            entry.sid,
            str(entry.messages),
            model=entry.model,
            mode=entry.mode,
            detail=detail,
            workspace=CREW_WORKSPACE_LABEL,
            title=entry.title,
            execution_id=execution_id,
        )

    def _transition(self, entry, marker, mtime, changed, now):
        events: list[tuple[LogEvent, bool]] = []
        if marker is None:
            return events
        # The first poll of sessions that already existed at startup is a silent replay.
        live = not (entry.bootstrapped and not entry.seen)
        previous = entry.marker
        if marker.kind == _TURN_START:
            if now - mtime > _OPEN_TURN_MAX_QUIET:
                return events  # abandoned turn, let it stay idle
            is_new_turn = (
                previous is None
                or previous.kind != _TURN_START
                or previous.execution_id != marker.execution_id
            )
            if is_new_turn:
                events.append((self._event(entry, EventType.START, marker.timestamp,
                                           execution_id=marker.execution_id), live))
                entry.last_emit = now
            if changed or now - entry.last_emit >= _HEARTBEAT_INTERVAL:
                if now - entry.last_emit >= 2.0 or is_new_turn:
                    events.append((self._event(entry, EventType.ACTIVITY, mtime,
                                               "Kiro Crew 正在工作",
                                               marker.execution_id), live))
                    entry.last_emit = now
            return events
        # turn_end
        first_sight = previous is None
        if not first_sight and previous.kind == _TURN_END and (
            previous.execution_id == marker.execution_id
        ):
            return events
        if first_sight and now - marker.timestamp > self.bootstrap_max_age:
            return events
        # A turn that finished before we ever saw it open is replayed silently.
        notify = live
        reason = marker.stop_reason
        if reason == "end_turn":
            events.append((self._event(entry, EventType.SUCCESS, marker.timestamp,
                                       "任务已完成", marker.execution_id), notify))
        elif reason == "cancelled":
            events.append((self._event(entry, EventType.CANCEL, marker.timestamp,
                                       execution_id=marker.execution_id), notify))
        elif reason in ("error", "content_filtered", "max_turn_requests"):
            detail = {"error": "Kiro Crew 执行出现异常",
                      "content_filtered": "内容被过滤，任务已中止",
                      "max_turn_requests": "达到单轮请求上限"}[reason]
            events.append((self._event(entry, EventType.ERROR, marker.timestamp,
                                       detail, marker.execution_id), notify))
        return events

    # -- archive tail ------------------------------------------------------
    def _marker_for(self, entry: _Entry, size: int) -> _Marker | None:
        """Newest turn marker. Scans only bytes appended since the last call;
        the first call walks backwards because tool screenshots can push the
        newest marker many MB from the end of the file."""
        if entry.scan_pos <= 0 or size < entry.scan_pos:
            marker = self._scan_backwards(entry.messages, size)
            entry.scan_pos = self._complete_end(entry.messages, size)
            return marker
        if size == entry.scan_pos:
            return entry.marker
        end = self._complete_end(entry.messages, size)
        if end <= entry.scan_pos:
            return entry.marker
        try:
            with open(entry.messages, "rb") as handle:
                handle.seek(entry.scan_pos)
                data = handle.read(end - entry.scan_pos)
        except OSError:
            return entry.marker
        entry.scan_pos = end
        found = self._newest_in(data.split(b"\n"))
        return found or entry.marker

    @staticmethod
    def _complete_end(path: Path, size: int) -> int:
        """Offset just past the last newline, so a half-written line is rescanned."""
        try:
            with open(path, "rb") as handle:
                handle.seek(max(0, size - 65536))
                tail = handle.read()
        except OSError:
            return size
        cut = tail.rfind(b"\n")
        return size if cut < 0 else max(0, size - 65536) + cut + 1

    def _scan_backwards(self, path: Path, size: int) -> _Marker | None:
        block = 1024 * 1024
        pos = size
        carry = b""
        scanned = 0
        while pos > 0 and scanned < _MAX_BACKSCAN:
            start = max(0, pos - block)
            try:
                with open(path, "rb") as handle:
                    handle.seek(start)
                    data = handle.read(pos - start) + carry
            except OSError:
                return None
            lines = data.split(b"\n")
            # lines[0] may be cut by the block boundary; carry it into the next block.
            carry = lines.pop(0) if start > 0 else b""
            if start == 0:
                lines = data.split(b"\n")
                carry = b""
            found = self._newest_in(lines)
            if found:
                return found
            scanned += pos - start
            pos = start
        return None

    @staticmethod
    def _newest_in(lines: list[bytes]) -> _Marker | None:
        for raw in reversed(lines):
            if not raw or not any(m in raw for m in _MARKERS):
                continue
            try:
                record = json.loads(raw.decode("utf-8", errors="replace"))
                payload = record.get("payload")
            except (ValueError, AttributeError):
                continue
            kind = payload.get("type") if isinstance(payload, dict) else None
            if kind in (_TURN_START, _TURN_END):
                return _Marker(
                    kind=kind,
                    stop_reason=str(payload.get("stopReason") or ""),
                    timestamp=_parse_ts(record.get("timestamp", "")),
                    execution_id=str(payload.get("executionId") or ""),
                )
        return None


_SHARED_MAP = CrewSessionMap()


def crew_jump_target(session_id: str, archive_dir: Path | None = None) -> str:
    """kirocrew:// URL for a Crew session, "" when it is not a mapped Crew chat."""
    return _SHARED_MAP.url_for(session_id)


def is_crew_session(session_id: str, archive_dir: Path | None = None) -> bool:
    if _SHARED_MAP.map_key(session_id):
        return True
    base = Path(archive_dir or KIRO_SESSION_ARCHIVE_DIR).expanduser()
    for candidate in base.glob(f"*/{session_id}/session.json"):
        return _is_crew_meta(_read_json(candidate))
    return False

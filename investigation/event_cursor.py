"""Concurrency-safe SSE event cursor encoding and settlement logic."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re

from investigation.state import RuntimeErrorBase

CURSOR_PREFIX = "v1"
MAX_CURSOR_BYTES = 2048
MAX_TRACKED_SEEN = 512
DEFAULT_SETTLE_SECONDS = 30.0
MAX_SEQUENCE = 9_223_372_036_854_775_807

_UINT_RE = re.compile(r"^[0-9]{1,20}$")
_RANGE_RE = re.compile(r"^([0-9]{1,20})-([0-9]{1,20})$")


class EventCursorCapacityError(RuntimeErrorBase):
    """Another event cannot be acknowledged until the cursor settles."""


@dataclass(frozen=True)
class EventCursor:
    """Two-anchor cursor tracking a settled floor sequence plus seen tail IDs."""

    floor_seq: int = 0
    seen: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if type(self.floor_seq) is not int or not 0 <= self.floor_seq <= MAX_SEQUENCE:
            raise RuntimeErrorBase("invalid_event_cursor")
        if not isinstance(self.seen, tuple) or len(self.seen) > MAX_TRACKED_SEEN:
            raise RuntimeErrorBase("invalid_event_cursor")
        prev = self.floor_seq
        for seq in self.seen:
            if type(seq) is not int or seq <= prev or seq > MAX_SEQUENCE:
                raise RuntimeErrorBase("invalid_event_cursor")
            prev = seq


def _parse_utc_datetime(value: datetime | str) -> datetime:
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise RuntimeErrorBase("invalid_event_timestamp")
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_ranges(seen: tuple[int, ...]) -> str:
    if not seen:
        return ""
    ranges: list[str] = []
    start = seen[0]
    end = seen[0]
    for seq in seen[1:]:
        if seq == end + 1:
            end = seq
            continue
        ranges.append(f"{start}-{end}" if start < end else str(start))
        start = seq
        end = seq
    ranges.append(f"{start}-{end}" if start < end else str(start))
    return ",".join(ranges)


def _cursor_token(cursor: EventCursor) -> str:
    return f"{CURSOR_PREFIX}:{cursor.floor_seq}:{_format_ranges(cursor.seen)}"


def encode_event_cursor(cursor: EventCursor) -> str:
    """Serialize an EventCursor into an ASCII range-compressed cursor token."""
    encoded = _cursor_token(cursor)
    if len(encoded) > MAX_CURSOR_BYTES:
        raise RuntimeErrorBase("invalid_event_cursor")
    return encoded


def decode_event_cursor(raw: str) -> EventCursor:
    """Parse and strictly validate a client-supplied cursor or Last-Event-ID."""
    if not isinstance(raw, str) or not raw or not raw.isascii():
        raise RuntimeErrorBase("invalid_event_cursor")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise RuntimeErrorBase("invalid_event_cursor")
    if len(raw.encode("utf-8")) > MAX_CURSOR_BYTES:
        raise RuntimeErrorBase("invalid_event_cursor")

    if _UINT_RE.fullmatch(raw):
        floor_seq = int(raw)
        if floor_seq > MAX_SEQUENCE:
            raise RuntimeErrorBase("invalid_event_cursor")
        return EventCursor(floor_seq=floor_seq, seen=())

    parts = raw.split(":")
    if len(parts) != 3 or parts[0] != CURSOR_PREFIX:
        raise RuntimeErrorBase("invalid_event_cursor")
    if not _UINT_RE.fullmatch(parts[1]):
        raise RuntimeErrorBase("invalid_event_cursor")
    floor_seq = int(parts[1])
    if floor_seq > MAX_SEQUENCE:
        raise RuntimeErrorBase("invalid_event_cursor")

    ranges_part = parts[2]
    if not ranges_part:
        return EventCursor(floor_seq=floor_seq, seen=())

    seen: list[int] = []
    prev = floor_seq
    for token in ranges_part.split(","):
        if not token:
            raise RuntimeErrorBase("invalid_event_cursor")
        if _UINT_RE.fullmatch(token):
            seq = int(token)
            if seq <= prev or seq > MAX_SEQUENCE:
                raise RuntimeErrorBase("invalid_event_cursor")
            if len(seen) >= MAX_TRACKED_SEEN:
                raise RuntimeErrorBase("invalid_event_cursor")
            seen.append(seq)
            prev = seq
            continue

        match = _RANGE_RE.fullmatch(token)
        if match is None:
            raise RuntimeErrorBase("invalid_event_cursor")
        start = int(match.group(1))
        end = int(match.group(2))
        if start >= end or start <= prev or end > MAX_SEQUENCE:
            raise RuntimeErrorBase("invalid_event_cursor")
        span = end - start + 1
        if len(seen) + span > MAX_TRACKED_SEEN:
            raise RuntimeErrorBase("invalid_event_cursor")
        seen.extend(range(start, end + 1))
        prev = end

    return EventCursor(floor_seq=floor_seq, seen=tuple(seen))


def advance_event_cursor(
    cursor: EventCursor,
    delivered_rows: list[dict],
    *,
    now: datetime,
    settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    seen_timestamps: dict[int, datetime] | None = None,
    settle_through: int | None = None,
) -> tuple[EventCursor, dict[int, datetime]]:
    """Fold the settled prefix up to the last fully delivered sequence."""
    now_utc = _parse_utc_datetime(now)
    cutoff = now_utc - timedelta(seconds=max(0.0, float(settle_seconds)))
    ts_map = dict(seen_timestamps or {})
    floor_seq = cursor.floor_seq
    seen_set = {seq for seq in cursor.seen if seq > floor_seq}

    for row in delivered_rows:
        seq = row.get("sequence")
        if type(seq) is not int or seq <= floor_seq or seq > MAX_SEQUENCE:
            continue
        seen_set.add(seq)
        raw_ts = row.get("timestamp")
        if raw_ts is not None:
            ts_map[seq] = _parse_utc_datetime(raw_ts)

    ordered = sorted(seen_set)
    # Only settle a contiguous prefix whose timestamps are older than the
    # out-of-order commit window so late-committing smaller IDs stay reachable.
    settled_count = 0
    for seq in ordered:
        if settle_through is not None and seq > settle_through:
            break
        seq_ts = ts_map.get(seq)
        if seq_ts is None or seq_ts > cutoff:
            break
        floor_seq = seq
        settled_count += 1
    remaining = ordered[settled_count:]

    if len(remaining) > MAX_TRACKED_SEEN:
        raise EventCursorCapacityError("event_cursor_capacity")

    next_cursor = EventCursor(floor_seq=floor_seq, seen=tuple(remaining))
    if len(_cursor_token(next_cursor)) > MAX_CURSOR_BYTES:
        if delivered_rows:
            raise EventCursorCapacityError("event_cursor_capacity")
        # Folding part of a range can lengthen the floor before shortening seen.
        next_cursor = cursor

    trimmed_ts = {seq: ts_map[seq] for seq in next_cursor.seen if seq in ts_map}
    return next_cursor, trimmed_ts

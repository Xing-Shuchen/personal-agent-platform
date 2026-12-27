"""Calendar revisions and windowed occurrences shared by the snapshot and free/busy tool."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.rrule import rruleset, rrulestr
from icalendar import Event

try:
    from . import bronze, db
    from .schema import build_record, compute_dedup_key
except ImportError:  # direct CLI
    import bronze
    import db
    from schema import build_record, compute_dedup_key

SYSTEM = "vdirsyncer_caldav"


def _time(value: Any, default: str) -> datetime:
    dt = value.dt
    if isinstance(dt, date) and not isinstance(dt, datetime):
        dt = datetime.combine(dt, time.min)
    if not isinstance(dt, datetime):
        raise ValueError("invalid calendar time")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(str(value.params.get("TZID", default))))
    return dt


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _many(event: Event, key: str) -> list:
    value = event.get(key, [])
    return value if isinstance(value, list) else [value]


def _schedule(start: datetime, fields: dict) -> rruleset:
    schedule = rruleset()
    schedule.rdate(start)
    for rule in fields.get("rrules", []):
        if re.search(r"(?:^|;)INTERVAL=(?:0+|-\d+)(?:;|$)", rule):
            raise ValueError("recurrence interval must advance")
        # dateutil requires an aware UNTIL when DTSTART has a time zone.
        until = re.search(r"(?:^|;)UNTIL=(\d{8}(?:T\d{6})?)(?:;|$)", rule)
        if until:
            raw = until[1]
            stop = datetime.strptime(raw, "%Y%m%d" if len(raw) == 8 else "%Y%m%dT%H%M%S")
            utc = stop.replace(tzinfo=start.tzinfo).astimezone(timezone.utc)
            rule = rule.replace("UNTIL=" + raw, utc.strftime("UNTIL=%Y%m%dT%H%M%SZ"))
        schedule.rrule(rrulestr(rule, dtstart=start))
    for field, add in (("rdates", schedule.rdate), ("exdates", schedule.exdate)):
        for point in fields.get(field, []):
            add(datetime.fromisoformat(point).astimezone(start.tzinfo))
    return schedule


def _parse(block: str, default: str, cancelled: bool) -> tuple[dict, datetime | None, datetime | None]:
    event = Event.from_ical(block)
    if event.errors:
        raise ValueError("invalid calendar properties")
    start = _time(event["DTSTART"], default) if "DTSTART" in event else None
    tzid = str(getattr(start.tzinfo, "key", None) or "UTC") if start else default
    instance = _time(event["RECURRENCE-ID"], default) if "RECURRENCE-ID" in event else None
    cancelled = cancelled or str(event.get("STATUS", "")).upper() == "CANCELLED"
    if start is None and not cancelled:
        raise ValueError("missing event start")
    if start is None:
        start = instance
    end = None
    if "DTEND" in event:
        end = _time(event["DTEND"], tzid)
    elif "DURATION" in event and start:
        end = start + event.decoded("DURATION")
    elif "DTSTART" in event and not isinstance(event["DTSTART"].dt, datetime):
        end = start + timedelta(days=1)
    if start and end and end < start:
        raise ValueError("event ends before it starts")
    stamp = event.get("LAST-MODIFIED") or event.get("DTSTAMP")
    fields = {
        "uid": str(event.get("UID") or "") or None,
        "recurrence_id": _utc(instance) if instance else None,
        "sequence": int(event.get("SEQUENCE", 0)),
        "stamp": _utc(_time(stamp, "UTC")) if stamp else "",
        "cancelled": cancelled,
        "title": str(event.get("SUMMARY", "Untitled Event")),
        "location": str(event.get("LOCATION", "")),
        "is_external_meeting": "ATTENDEE" in event,
        "transparent": str(event.get("TRANSP", "")).upper() == "TRANSPARENT",
        "tzid": tzid,
        "rrules": [rule.to_ical().decode() for rule in _many(event, "RRULE")],
    }
    for key in ("RDATE", "EXDATE"):
        fields[key.lower() + "s"] = [_utc(_time(v, tzid)) for part in _many(event, key) for v in part.dts]
    if start and fields["rrules"]:
        _schedule(start, fields)  # Reject bad rules before persisting them.
    return fields, start, end


def _key(scope: str, uid: str, instance: str | None) -> str:
    return compute_dedup_key(SYSTEM, native_id=json.dumps([scope, uid, instance]))


def ingest_event(layout: db.PDSLayout, conn: sqlite3.Connection, block: str, unit: bronze.Unit,
                 ref: str, tz_name: str, *, method_cancel: bool = False) -> str:
    fields, start, end = _parse(block, tz_name, method_cancel)
    path = Path(ref.rpartition("#")[0])
    # vdirsyncer stores one collection per directory, often one file per event.
    scope = path.parent.as_posix()
    fields["calendar_id"] = scope
    uid = fields["uid"]
    raw_fields = bronze.event_fields(block)
    native = bronze.event_native_id(uid, raw_fields) if uid else None
    synthetic = f"{path.stem}_{unit.anchor.split('=')[-1]}"
    legacy = compute_dedup_key(SYSTEM, native_id=native or bronze.event_native_id(synthetic, raw_fields))
    key = _key(scope, uid, fields["recurrence_id"]) if uid else unit.anonymous_key(SYSTEM, ref)
    version = fields["sequence"], fields["stamp"]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM records WHERE dedup_key=?", (key,)).fetchone()
        if old is None:
            # Adopt a pre-upgrade record only in its own calendar.
            prior = conn.execute("SELECT * FROM records WHERE dedup_key=?", (legacy,)).fetchone()
            if prior and Path(prior["source_raw_ref"]).parent == path.parent:
                conn.execute("UPDATE records SET dedup_key=? WHERE record_id=?", (key, prior["record_id"]))
                old = prior
        cancelled = conn.execute("SELECT sequence,stamp FROM calendar_cancellations WHERE dedup_key=?", (key,)).fetchone()
        if cancelled and version <= tuple(cancelled):
            return "duplicates"
        # Keep the series cancellation boundary even after reactivation. It
        # invalidates detached overrides from the previous invitation, including
        # exceptions that arrived before the master or in a different file.
        if fields["cancelled"] and not fields["recurrence_id"]:
            conn.execute("INSERT OR REPLACE INTO calendar_cancellations VALUES (?,?,?)", (key, *version))
        if old:
            previous = json.loads(old["payload_json"])
            prev_version = previous.get("sequence", 0), previous.get("stamp", "")
            if version < prev_version or (version == prev_version and previous.get("cancelled") and not fields["cancelled"]):
                return "duplicates"
        if not start and not old:
            return "cancelled"
        # A cancellation can have no DTSTART. Keep the last known time only as
        # history. Superseded instances also suppress their original slot.
        zone = ZoneInfo(tz_name)
        record = build_record(
            domain="calendar", entity_type="calendar_event",
            occurred_at=start.astimezone(zone).isoformat() if start else old["occurred_at"],
            ended_at=end.astimezone(zone).isoformat() if end else None,
            source_system=SYSTEM, source_channel="caldav_ics", native_id=native, source_raw_ref=ref,
            ingestor_version="cal-sync/2.0.0", sensitivity="L2", authority_tier=2, confidence=1.0,
            status="superseded" if fields["cancelled"] else "active", dedup_key=key,
            redacted_summary=f"日程: {fields['title']}" + (f" @ {fields['location']}" if fields["location"] else ""),
            payload=fields, tags=["calendar", "external-meeting" if fields["is_external_meeting"] else "internal-block"],
            tz_name=tz_name,
        )
        outcome = db.upsert_projection(conn, record, tombstones_db=layout.tombstones_db,
                                       source_digest=unit.digest, legacy_key=legacy)
        return "cancelled" if fields["cancelled"] and outcome != "duplicates" else outcome


def occurrences(conn: sqlite3.Connection, start: datetime, end: datetime, *, busy_only: bool = False) -> list[dict]:
    """Expand masters in their local time and apply moved/cancelled exceptions before filtering."""
    if end <= start:
        return []
    events = []
    exceptions = set()
    inactive = set()
    active_masters = set()
    cancelled_series = set()
    # Read-only clients may still be looking at a pre-migration database.
    cutoffs = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='calendar_cancellations'").fetchone():
        cutoffs = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT dedup_key,sequence,stamp FROM calendar_cancellations"
        )}
    for row in conn.execute(
        "SELECT record_id,logical_date,occurred_at,ended_at,timezone,payload_json,redacted_summary,authority_tier,status "
        "FROM records WHERE domain='calendar'"
    ):
        data = json.loads(row["payload_json"])
        series = (data.get("calendar_id"), data.get("uid") or row["record_id"])
        if data.get("recurrence_id"):
            cutoff = cutoffs.get(_key(*series, None)) if cutoffs else None
            if cutoff:
                cancelled_series.add(series)
                if (data.get("sequence", 0), data.get("stamp", "")) <= cutoff:
                    continue
            exceptions.add((series, data["recurrence_id"]))
        elif row["status"] != "active":
            inactive.add(series)
        else:
            active_masters.add(series)
        if row["status"] == "active" and not (busy_only and data.get("transparent")):
            events.append((row, data, series))

    inactive.update(cancelled_series - active_masters)
    result = []
    for row, data, series in events:
        if series in inactive:
            continue
        local = ZoneInfo(row["timezone"])
        zone = ZoneInfo(data.get("tzid") or row["timezone"])
        first = datetime.fromisoformat(row["occurred_at"]).astimezone(zone)
        finish = datetime.fromisoformat(row["ended_at"]).astimezone(zone) if row["ended_at"] else first
        duration = finish - first
        # A timed event with no end is a point reminder. It remains visible
        # in the agenda, but only positive-duration intervals block time.
        if busy_only and duration <= timedelta(0):
            continue
        schedule = _schedule(first, data)
        for point in schedule.xafter(start.astimezone(zone) - duration, inc=True):
            if point >= end:
                break
            if not data.get("recurrence_id") and (series, _utc(point)) in exceptions:
                continue
            stop = point + duration
            if stop <= start and point < start:
                continue
            visible = point.astimezone(local)
            result.append({**dict(row),
                           "occurred_at": visible.isoformat(), "ended_at": stop.astimezone(local).isoformat()})
    return sorted(result, key=lambda r: r["occurred_at"])

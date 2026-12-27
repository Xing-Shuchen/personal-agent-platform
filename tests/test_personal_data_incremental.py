"""Offline checks for interrupted synchronization and mutable source data."""

from email.message import EmailMessage
from importlib import import_module
import json

import pytest

runtime = "agents.personal-data-sync.runtime"
db = import_module(f"{runtime}.db")
imap = import_module(f"{runtime}.imap_collector")
ingestors = import_module(f"{runtime}.ingestors")
lifecycle = import_module(f"{runtime}.lifecycle")
security = import_module(f"{runtime}.security")
wechat = import_module(f"{runtime}.wechat_pay_bridge")


@pytest.fixture
def store(tmp_path):
    layout, conn = db.initialize(tmp_path / "store")
    try:
        yield layout, conn, security.SecretScanner(layout.secret_patterns_toml)
    finally:
        conn.close()


@pytest.mark.parametrize("split", ["prefix", "utf8", "newline", "old_cursor"])
def test_pay_bridge_only_checkpoints_complete_lines(store, tmp_path, split):
    layout, conn, _ = store
    path = tmp_path / "journal.jsonl"
    message = "微信支付凭证\n付款金额：￥36.80\n收款方：示例书店\n支付方式：零钱\n交易单号：4200009988776655\n"
    row = json.dumps({"local_id": 3, "conversation_id": "gh_3dfda90e39d6", "create_time": 1765773600,
                      "message_content": message}, ensure_ascii=False).encode() + b"\n"
    cut = {"prefix": 19, "utf8": row.index("微".encode()) + 1,
           "newline": len(row) - 1, "old_cursor": len(row) // 2}[split]
    prefix = b"{}\n{invalid}\n[]\n"
    path.write_bytes(prefix + row[:cut])
    if split == "old_cursor":
        db.record_sync_success(conn, "wechat_archivist_pay", "consumption", cursor_value=json.dumps({
            "inode": path.stat().st_ino, "byte_offset": len(prefix) + cut,
        }))
    first = wechat.ingest_wechat_pay_archive(*store, archive_path=path)
    assert first["inserted"] == 0 and first["byte_offset"] == len(prefix)
    assert first["partial_tail"] and first["malformed_lines"] == 2
    with path.open("ab") as out:
        out.write(row[cut:])
    second = wechat.ingest_wechat_pay_archive(*store, archive_path=path)
    assert second["inserted"] == 1 and second["byte_offset"] == path.stat().st_size
    assert not second["partial_tail"] and second["malformed_lines"] == 0
    assert wechat.ingest_wechat_pay_archive(*store, archive_path=path)["lines_scanned"] == 0
    rows = conn.execute("SELECT counterparty, amount_minor FROM v_transactions").fetchall()
    assert [tuple(r) for r in rows] == [("示例书店", 3680)]


class FakeMailbox:
    def __init__(self, *, validity=21):
        self.validity = validity
        self.messages = {}
        self.dropped = {}
        self.fetched = []

    def select(self, folder, readonly):
        assert readonly
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        assert code == "UIDVALIDITY"
        return code, [str(self.validity).encode()]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [" ".join(map(str, reversed(self.messages))).encode()]
        assert cmd == "FETCH"
        uid = int(args[0])
        self.fetched.append(uid)
        if uid in self.dropped:
            return self.dropped[uid]
        return "OK", [(b"1 (RFC822)", self.messages[uid])]


def _folder(store, client, folder="INBOX", account="fake", **overrides):
    layout, conn, scanner = store
    config = dict(name=account, initial_lookback_days=10, max_messages_per_run=10, extract_csv_bills=True)
    return imap._sync_single_folder(
        client, account={**config, **overrides}, folder=folder, layout=layout, conn=conn, scanner=scanner)


def _bill(label, msg_id=None):
    msg = EmailMessage()
    msg["Subject"] = "Statement " + label
    if msg_id:
        msg["Message-ID"] = f"<{msg_id}>"
    msg.set_content(label)
    msg.add_attachment(f"id,amount\n{label},12\n".encode(), maintype="text", subtype="csv", filename="bill.csv")
    return msg.as_bytes()


@pytest.mark.parametrize("response", [("NO", []), ("OK", []), ("OK", [b")"]), ("OK", [(b"1", b"")])])
def test_imap_retries_from_the_first_gap_without_losing_later_mail(store, response):
    layout, conn, _ = store
    client = FakeMailbox()
    client.messages = {4: _bill("one"), 7: _bill("two"), 13: _bill("three")}
    client.dropped[7] = response
    failed = _folder(store, client)
    assert failed["status"] != "ok" and failed["failed_uid"] == 7
    assert client.fetched == [4, 7]
    saved = db.get_sync_cursor(conn, "imap:fake:INBOX")
    assert json.loads(saved["cursor_value"])["last_uid"] == 4
    assert not saved["last_success_at"]
    client.dropped.clear()
    assert _folder(store, client)["last_uid"] == 13
    assert client.fetched == [4, 7, 7, 13]
    assert len(list(layout.maildir.rglob("*.eml"))) == 3
    assert len(list(layout.inbox_drop_dir.rglob("*.csv"))) == 3


def test_imap_expunged_uid_is_not_a_permanent_gap(store):
    client = FakeMailbox()
    client.messages = {1: _bill("one"), 3: _bill("another")}
    client.dropped[1] = ("OK", [None])
    assert _folder(store, client)["failed_uid"] == 1
    del client.messages[1]
    assert _folder(store, client)["last_uid"] == 3
    assert client.fetched == [1, 3]


def test_imap_message_and_attachment_paths_include_folder_account_and_uidvalidity(store):
    layout, conn, _ = store
    client = FakeMailbox()
    for i, (folder, acct, validity) in enumerate([
        ("INBOX", "fake", 21), ("Sent/A", "fake", 21), ("Sent A", "fake", 21),
        ("Sent/A", "fake", 22), ("Sent/A", "other", 21),
    ]):
        client.validity = validity
        client.messages = {1: _bill(f"label-{i}")}
        assert _folder(store, client, folder, acct)["fetched"] == 1
        assert _folder(store, client, folder, acct)["fetched"] == 0
    paths = list(layout.maildir.rglob("*.eml"))
    csvs = list(layout.inbox_drop_dir.rglob("*.csv"))
    assert len(paths) == len(csvs) == 5
    assert len({p.read_bytes() for p in paths}) == len({p.read_bytes() for p in csvs}) == 5
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in paths + csvs)
    assert ingestors.ingest_maildir(*store)["inserted"] == 5


def test_imap_migrates_legacy_cursor_and_keeps_logical_message_dedup_separate(store):
    layout, conn, _ = store
    old = layout.maildir / "fake" / "21_1.eml"
    old.parent.mkdir()
    original = _bill("old", "same@example.test")
    old.write_bytes(original)
    client = FakeMailbox()
    client.messages = {1: _bill("new", "same@example.test"), 2: _bill("other", "second@example.test")}
    db.record_sync_success(conn, "imap:fake:Sent", "email", json.dumps({"uidvalidity": "21", "last_uid": 2}))
    assert _folder(store, client, "Sent", max_messages_per_run=1)["more_pending"]
    assert _folder(store, client, "Sent")["last_uid"] == 2
    assert old.read_bytes() == original
    assert len(list(layout.maildir.rglob("*.eml"))) == 3
    assert ingestors.ingest_maildir(*store)["inserted"] == 2
    assert _folder(store, client, "Sent")["fetched"] == 0


def test_imap_retries_interrupted_attachment_publish_and_does_not_restore_purged_mail(store, monkeypatch):
    layout, conn, _ = store
    client = FakeMailbox()
    client.messages = {1: _bill("one", "one@example.test")}
    with monkeypatch.context() as patch:
        save = imap._save_part

        def fail_csv(path, data):
            if path.suffix == ".csv":
                raise OSError("disk unavailable")
            return save(path, data)

        patch.setattr(imap, "_save_part", fail_csv)
        assert _folder(store, client)["failed_uid"] == 1
    assert not list(layout.inbox_drop_dir.rglob("*.csv"))
    assert _folder(store, client)["extracted_csvs"] == 1
    assert ingestors.ingest_maildir(*store)["inserted"] == 1
    rid = conn.execute("SELECT record_id FROM records WHERE domain='email'").fetchone()[0]
    lifecycle.forget_records(layout, conn, record_id=rid, purge_bronze=True)
    client.validity += 1
    assert _folder(store, client)["last_uid"] == 1
    assert not list(layout.maildir.rglob("*.eml"))
    assert len(list(layout.inbox_drop_dir.rglob("*.csv"))) == 1


def test_imap_failed_folder_reports_partial_progress_and_isolates_backoff(store, monkeypatch):
    layout, conn, _ = store
    config = layout.config_dir / "imap_accounts.yaml"
    config.write_text("accounts:\n  - name: fake\n    username: demo\n    host: example.invalid\n"
                      "    folders: [INBOX, Sent]\n    password_env: DEMO_MAIL\n")
    monkeypatch.setenv("DEMO_MAIL", "synthetic")

    class Client(FakeMailbox):
        def login(self, *args):
            pass

        def logout(self):
            pass

        def select(self, folder, readonly):
            self.messages = {5: _bill("message")}
            self.dropped = {5: ("NO", [])} if folder == "INBOX" else {}
            return super().select(folder, readonly)

    result = imap.sync_imap_accounts(*store, config_path=config, imap_factory=lambda *args: Client())
    assert result["status"] == result["accounts"][0]["status"] == "partial"
    assert result["total_fetched"] == 1
    assert db.get_sync_cursor(conn, "imap:fake:INBOX")["last_error"]
    assert db.get_sync_cursor(conn, "imap:fake:Sent")["consecutive_failures"] == 0
    cli = import_module(f"{runtime}.cli")
    monkeypatch.delenv("DEMO_MAIL")
    assert cli.main(["--pds-root", str(layout.root), "sync-imap", "--no-ingest"]) == 1


def _step(hour, steps, device="phone"):
    return json.dumps(dict(occurred_at=f"2026-02-11T{hour}:00+08:00", entity_type="step_bucket",
                           device_type=device, steps=steps)) + "\n"


def _daily(conn):
    rows = conn.execute("SELECT * FROM records WHERE entity_type='daily_health_summary' AND status='active'").fetchall()
    assert len(rows) == 1
    return rows[0], json.loads(rows[0]["payload_json"])


def test_step_recalculation_matches_a_full_rebuild_and_does_not_revive_hidden_days(store, tmp_path):
    layout, conn, _ = store
    phone = layout.health_dir / "phone.jsonl"
    phone.write_text(_step("09:00", 100))
    assert ingestors.ingest_health_jsonl(*store)["inserted"] == 1
    original, _ = _daily(conn)
    phone.write_text(phone.read_text() + _step("10:05", 200))
    assert ingestors.ingest_health_jsonl(*store)["updated"] == 1
    row, payload = _daily(conn)
    assert row["record_id"] == original["record_id"] and payload["steps"] == 300
    watch = layout.health_dir / "watch.jsonl"
    watch.write_text(_step("09:09", 175, "watch"))
    assert ingestors.ingest_health_jsonl(*store)["updated"] == 1
    row, payload = _daily(conn)
    assert payload["steps"] == 375 and payload["buckets_count"] == 2
    refs = ["bronze/health/watch.jsonl#L1", "bronze/health/phone.jsonl#L2"]
    assert payload["source_refs"] == refs and row["source_raw_ref"] == refs[0]
    tools = import_module(f"{runtime}.mcp_tools").PDSMCPToolbox(layout)
    assert tools.pds_get_record_lineage(row["record_id"])["source_refs"] == refs
    assert ingestors.ingest_health_jsonl(*store)["updated"] == 0
    assert dict(_daily(conn)[0]) == dict(row)
    rebuilt, fresh = db.initialize(tmp_path / "fresh")
    try:
        for source in (phone, watch):
            (rebuilt.health_dir / source.name).write_bytes(source.read_bytes())
        ingestors.ingest_health_jsonl(rebuilt, fresh, security.SecretScanner(rebuilt.secret_patterns_toml))
        assert _daily(fresh)[1] == payload
    finally:
        fresh.close()
    lifecycle.forget_records(layout, conn, record_id=row["record_id"])
    watch.write_text(_step("09:09", 180, "watch"))
    assert ingestors.ingest_health_jsonl(*store)["updated"] == 0
    assert not conn.execute("SELECT 1 FROM records WHERE status='active'").fetchone()


def test_step_lineage_rebases_every_contributing_row_after_sleep_purge(store):
    layout, conn, _ = store
    first = layout.health_dir / "a.jsonl"
    second = layout.health_dir / "b.jsonl"
    first.write_text(_step("09:00", 10))
    second.write_text(json.dumps({"occurred_at": "2026-02-11T08:00:00+08:00", "duration_s": 300,
                                  "entity_type": "sleep_session", "native_id": "sleep"}) + "\n"
                      + _step("10:00", 20) + _step("11:00", 30))
    ingestors.ingest_health_jsonl(*store)
    sleep_id = conn.execute("SELECT record_id FROM records WHERE entity_type='sleep_session'").fetchone()[0]
    lifecycle.forget_records(layout, conn, record_id=sleep_id, purge_bronze=True)
    row, payload = _daily(conn)
    assert payload["source_refs"] == [
        "bronze/health/a.jsonl#L1", "bronze/health/b.jsonl#L1", "bronze/health/b.jsonl#L2"]
    assert payload["steps"] == 60
    assert ingestors.ingest_health_jsonl(*store)["updated"] == 0
    assert _daily(conn)[0]["record_id"] == row["record_id"]


def _event(uid, fields):
    return f"BEGIN:VEVENT\nUID:{uid}\n{fields}\nEND:VEVENT\n"


def _calendar(store, events, relative="events.ics", method="PUBLISH"):
    path = store[0].caldav_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"BEGIN:VCALENDAR\nVERSION:2.0\nMETHOD:{method}\n{events}END:VCALENDAR\n")
    return ingestors.ingest_calendar_ics(*store)


def _busy(store, start, end, profile="Profile_A"):
    tools = import_module(f"{runtime}.mcp_tools").PDSMCPToolbox(store[0])
    return tools.pds_check_calendar_freebusy(start, end, session_profile=profile)["busy_blocks"]


def test_calendar_revisions_cancel_and_restore_with_stable_identity_and_current_source(store):
    layout, conn, _ = store
    def revision(hour, seq, stamp):
        return _event("meeting", f"DTSTART:20261215T{hour:02}0000\nDTEND:20261215T{hour+1:02}0000\n"
                      f"SUMMARY:Meeting {hour}\nSEQUENCE:{seq}\nDTSTAMP:20261201T{stamp:02}0000Z")

    assert _calendar(store, revision(9, 1, 8))["inserted"] == 1
    rid = conn.execute("SELECT record_id FROM records").fetchone()[0]
    assert _calendar(store, revision(14, 2, 8))["updated"] == 1
    assert _calendar(store, revision(16, 2, 9))["updated"] == 1
    assert _calendar(store, revision(12, 1, 10))["updated"] == 0
    assert _calendar(store, revision(14, 2, 8))["updated"] == 0
    start, end = "2026-12-15T00:00:00+08:00", "2026-12-16T00:00:00+08:00"
    current, = _busy(store, start, end)
    assert current["record_id"] == rid and current["start"][11:16] == "16:00"
    _calendar(store, _event("meeting", "SEQUENCE:3\nSTATUS:CANCELLED"))
    assert _busy(store, start, end) == []
    _calendar(store, revision(9, 1, 9))
    assert _busy(store, start, end) == []
    _calendar(store, revision(11, 4, 10))
    assert _busy(store, start, end)[0]["record_id"] == rid
    assert _calendar(store, revision(11, 4, 10))["updated"] == 0
    lifecycle.forget_records(layout, conn, record_id=rid, purge_bronze=True)
    assert "BEGIN:VEVENT" not in (layout.caldav_dir / "events.ics").read_text()
    _calendar(store, revision(13, 5, 11))
    assert _busy(store, start, end) == []


def test_calendar_earlier_cancellation_is_remembered_and_uid_is_scoped_by_calendar(store):
    cancellation = _event("shared", "SEQUENCE:4")
    event = _event("shared", "DTSTART:20261215T140000\nDTEND:20261215T153000\nSEQUENCE:3")
    _calendar(store, cancellation, "work/meeting.ics", method="CANCEL")
    _calendar(store, event, "work/meeting.ics")
    assert not _busy(store, "2026-12-15T14:00", "2026-12-15T15:30")
    _calendar(store, event, "home/meeting.ics")
    assert len(_busy(store, "2026-12-15T14:00", "2026-12-15T15:30")) == 1
    _calendar(store, event.replace("SEQUENCE:3", "SEQUENCE:5"), "work/meeting.ics")
    assert len(_busy(store, "2026-12-15T14:00", "2026-12-15T15:30")) == 2


def test_calendar_weekly_dst_and_single_instance_override_in_both_busy_views(store):
    series = _event("standup", "DTSTART;TZID=America/New_York:20260301T090000\n"
                    "DTEND;TZID=America/New_York:20260301T100000\nRRULE:FREQ=WEEKLY;COUNT=5\n"
                    "EXDATE;TZID=America/New_York:20260329T090000\nSUMMARY:Recurring")
    override = _event("standup", "RECURRENCE-ID;TZID=America/New_York:20260315T090000\n"
                      "DTSTART;TZID=America/New_York:20260316T100000\nDURATION:PT45M\nSUMMARY:Moved")
    cancel = _event("standup", "RECURRENCE-ID;TZID=America/New_York:20260322T090000\nSTATUS:CANCELLED")
    _calendar(store, series + override + cancel)
    start, end = "2026-03-01T00:00:00Z", "2026-04-15T00:00:00Z"
    busy = _busy(store, start, end)
    assert [(b["title"], b["start"][:16]) for b in busy] == [
        ("Recurring", "2026-03-01T22:00"), ("Recurring", "2026-03-08T21:00"), ("Moved", "2026-03-16T22:00")]
    assert busy[-1]["end"][:16] == "2026-03-16T22:45"
    private = _busy(store, start, end, "Profile_D")
    assert len(private) == 3 and all(set(b) == {"status", "start", "end"} for b in private)
    assert _busy(store, "2026-03-08T14:00:00Z", "2026-03-08T15:00:00Z") == []
    assert _busy(store, "2026-03-08T12:00:00Z", "2026-03-08T13:00:00Z") == []
    assert _calendar(store, series + override + cancel)["updated"] == 0


def test_calendar_all_day_rdate_timezone_and_an_invalid_neighbor(store):
    invalid = _event("bad", "DTSTART;TZID=No/Such_Zone:20261212T110000")
    days = _event("days", "DTSTART;VALUE=DATE:20261215\nRDATE;VALUE=DATE:20261217\nSUMMARY:All day")
    result = _calendar(store, invalid + days)
    assert result["quarantined"] == 1
    assert _busy(store, "2026-12-16T00:00", "2026-12-17T00:00") == []
    days = _busy(store, "2026-12-15T00:00", "2026-12-18T00:00")
    assert [row["end"] for row in days] == ["2026-12-16T00:00:00+08:00", "2026-12-18T00:00:00+08:00"]


def test_recurring_snapshot_shows_instance_date_but_cites_the_stored_master(store):
    from datetime import datetime

    layout, conn, _ = store
    series = _event("weekly", "DTSTART:20261204T090000\nDURATION:PT30M\nRRULE:FREQ=WEEKLY;COUNT=6\nSUMMARY:Standup")
    _calendar(store, series)
    snapshot = import_module(f"{runtime}.snapshot")
    snapshot.compile_panorama_snapshot(layout, conn, now=datetime.fromisoformat("2026-12-16T12:00:00+08:00"))
    markdown = layout.snapshot_md.read_text()
    assert "2026-12-18" in markdown and "Standup" in markdown
    checked = lifecycle.verify_citations(conn, markdown)
    assert checked["verified_count"] == 1 and checked["all_valid"]


def test_adopt_pre_upgrade_calendar_without_duplicate_or_unhiding(store):
    layout, conn, _ = store
    schema = import_module(f"{runtime}.schema")
    record = schema.build_record(
        domain="calendar", entity_type="calendar_event", occurred_at="2026-01-01T09:00:00+08:00",
        source_system="vdirsyncer_caldav", source_channel="caldav_ics", native_id="old",
        source_raw_ref="bronze/caldav/events.ics#vevent=0", sensitivity="L2", authority_tier=2,
        redacted_summary="Old", payload={"uid": "old", "title": "Old"})
    db.insert_record(conn, record)
    event = _event("old", "DTSTART:20260101T110000\nDURATION:PT45M\nSUMMARY:Changed\nSEQUENCE:2")
    assert _calendar(store, event)["updated"] == 1
    row, = conn.execute("SELECT record_id,occurred_at FROM records").fetchall()
    assert row["record_id"] == record["record_id"] and row["occurred_at"][11:16] == "11:00"
    lifecycle.forget_records(layout, conn, record_id=record["record_id"])
    assert _calendar(store, event.replace("SEQUENCE:2", "SEQUENCE:3"))["updated"] == 0
    assert not _busy(store, "2026-01-01T00:00", "2026-01-02T00:00")


@pytest.mark.parametrize("cancel_first", [True, False])
def test_series_cancellation_hides_detached_instances_only_in_its_calendar(store, cancel_first):
    cancellation = _event("repeat", "SEQUENCE:3")
    moved = _event("repeat", "RECURRENCE-ID:20261215T090000\nDTSTART:20261215T103000\n"
                   "DURATION:PT30M\nSEQUENCE:2\nSUMMARY:Moved")
    master = _event("repeat", "DTSTART:20261214T090000\nRRULE:FREQ=DAILY;COUNT=2\n"
                    "DURATION:PT30M\nSEQUENCE:2\nSUMMARY:Regular")
    start, end = "2026-12-14T00:00", "2026-12-16T00:00"
    if not cancel_first:
        _calendar(store, master + moved, "work/repeat.ics")
        assert len(_busy(store, start, end)) == 2
    _calendar(store, cancellation, "work/repeat.ics", method="CANCEL")
    _calendar(store, moved + master, "work/repeat.ics")
    assert _busy(store, start, end) == []
    _calendar(store, master + moved, "other/repeat.ics")
    assert [event["title"] for event in _busy(store, start, end)] == ["Regular", "Moved"]
    _calendar(store, master.replace("SEQUENCE:2", "SEQUENCE:4"), "work/repeat.ics")
    assert [event["title"] for event in _busy(store, start, end)] == [
        "Regular", "Regular", "Regular", "Moved",
    ]
    _calendar(store, (master + moved).replace("SEQUENCE:2", "SEQUENCE:4"), "work/repeat.ics")
    assert [event["title"] for event in _busy(store, start, end)] == [
        "Regular", "Regular", "Moved", "Moved",
    ]


def test_configured_ingest_rules_load_on_all_supported_python_versions(tmp_path):
    path = tmp_path / "rules.toml"
    path.write_text('[[hard_block]]\nname = "sample"\npattern = "EXAMPLE"\n')
    scanner = security.SecretScanner(path)
    assert [rule[0] for rule in scanner.hard_rules] == ["sample"]
    path.write_text("[[invalid")
    with pytest.raises(ValueError):
        security.SecretScanner(path)


def test_freebusy_is_half_open_and_untimed_reminders_do_not_block_time(store):
    events = (_event("earlier", "DTSTART:20261215T090000\nDURATION:PT1H")
              + _event("later", "DTSTART:20261215T110000\nDURATION:PT1H")
              + _event("instant", "DTSTART:20261215T100000\nSUMMARY:Reminder")
              + _event("mark", "DTSTART:20261215T103000\nDURATION:PT0S"))
    _calendar(store, events)
    assert not _busy(store, "2026-12-15T10:00", "2026-12-15T11:00")
    assert len(_busy(store, "2026-12-15T09:59", "2026-12-15T11:01")) == 2
    calendar = import_module(f"{runtime}.calendar_events")
    schema = import_module(f"{runtime}.schema")
    items = calendar.occurrences(store[1], schema.parse_iso_datetime("2026-12-15T10:00"),
                                 schema.parse_iso_datetime("2026-12-15T11:00"))
    assert len(items) == 2  # zero-duration entries are still visible in snapshots


@pytest.mark.parametrize("excluded", [("notes", "2026-06-15", "L1"), ("thoughts", "2026-06-14", "L1"),
                                      ("thoughts", "2026-06-16", "L1"), ("thoughts", "2026-06-15", "unknown")])
def test_lexical_search_filters_before_rank_cutoff_and_normalization(store, excluded):
    layout = store[0]
    search = db.connect_search(layout.search_db)
    try:
        def add(rid, fields, text):
            row = (rid, *fields)
            search.execute("INSERT INTO records_fts VALUES(?,?,?,?,?,?)", (*row, rid, text))
            search.execute("INSERT INTO records_vec VALUES(?,?,?,?,?,?,?,?)",
                           (*row, 1, rid, text, json.dumps(db.compute_hashed_embedding(text))))
        add("visible", ("thoughts", "2026-06-15", "L1"), "café long description")
        for n in range(105):
            add(f"hidden-{n}", excluded, "cafe cafe cafe")
        search.commit()
    finally:
        search.close()
    tools = import_module(f"{runtime}.mcp_tools").PDSMCPToolbox(layout)
    hit, = tools.pds_search_hybrid("cafe", domains=["thoughts"], date_from="2026-06-15",
                                   date_to="2026-06-15")["hits"]
    assert hit["record_id"] == "visible" and hit["score"] >= 0.55


def test_imap_no_enabled_accounts_is_unconfigured_and_cli_errors_do_not_mutate_dry_run(
        store, monkeypatch, capsys):
    from argparse import Namespace

    layout, conn, _ = store
    config = layout.config_dir / "offline.yaml"
    config.write_text("accounts: []")
    assert imap.sync_imap_accounts(*store, config_path=config)["status"] == "unconfigured"
    config.write_text("accounts:\n  - {name: fake, username: demo, host: example.invalid, folders: [A, B]}\n")
    def unavailable(*args):
        raise OSError("fixture unavailable")
    monkeypatch.setattr(imap, "_resolve_password", unavailable)
    cli = import_module(f"{runtime}.cli")
    args = Namespace(config=config, pds_root=layout.root, dry_run=True, pretty=False, no_ingest=True)
    assert cli.cmd_sync_imap(args) == 1
    assert json.loads(capsys.readouterr().out)["imap_sync"]["status"] == "error"
    assert all(db.get_sync_cursor(conn, f"imap:fake:{folder}") is None for folder in ("A", "B"))
    args.dry_run = False
    assert cli.cmd_sync_imap(args) == 1
    assert all(db.get_sync_cursor(conn, f"imap:fake:{folder}")["consecutive_failures"] == 1
               for folder in ("A", "B"))


def _propose(layout):
    tools = import_module(f"{runtime}.mcp_tools").PDSMCPToolbox(layout)
    return tools.pds_propose_observation("goal_thought", "Review", {})["observation_id"]


@pytest.mark.parametrize("approve", [True, False])
def test_observation_reviews_are_idempotent_and_terminal(store, approve):
    layout, conn, _ = store
    oid = _propose(layout)
    first = lifecycle.promote_observation(layout, conn, oid, approve=approve)
    assert lifecycle.promote_observation(layout, conn, oid, approve=approve) == first
    with pytest.raises(ValueError):
        lifecycle.promote_observation(layout, conn, oid, approve=not approve)
    row = conn.execute("SELECT * FROM staging_observations").fetchone()
    assert row["status"] == first["status"]
    assert row["promoted_record_id"] == first.get("promoted_record_id")
    assert [r[0] for r in conn.execute("SELECT record_id FROM records")] == (
        [first["promoted_record_id"]] if approve else [])


def test_review_rolls_back_insert_and_adopts_existing_record_on_retry(store):
    import sqlite3

    layout, conn, _ = store
    oid = _propose(layout)
    conn.execute("""CREATE TRIGGER interrupt BEFORE UPDATE ON staging_observations
                    BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        lifecycle.promote_observation(layout, conn, oid)
    assert not conn.in_transaction and not conn.execute("SELECT 1 FROM records").fetchone()
    conn.execute("DROP TRIGGER interrupt")
    first = lifecycle.promote_observation(layout, conn, oid)
    with conn:
        conn.execute("UPDATE staging_observations SET promoted_record_id='dangling'")
    assert lifecycle.promote_observation(layout, conn, oid) == first
    assert conn.execute("SELECT promoted_record_id FROM staging_observations").fetchone()[0] == first["promoted_record_id"]
    with conn:
        conn.execute("UPDATE staging_observations SET status='pending', promoted_record_id=NULL")
    assert lifecycle.promote_observation(layout, conn, oid) == first
    with conn:
        conn.execute("UPDATE records SET status='tombstoned'")
        conn.execute("UPDATE staging_observations SET status='pending', promoted_record_id=NULL")
    with pytest.raises(ValueError):
        lifecycle.promote_observation(layout, conn, oid)
    assert conn.execute("SELECT status FROM staging_observations").fetchone()[0] == "pending"


def _shop(store, payments, orders):
    layout, conn, _ = store
    when = "2026-11-11T09:30:00+08:00"
    (layout.inbox_drop_dir / "finance/pays.csv").write_text(
        "system,native_id,counterparty,occurred_at,amount,currency,direction,status\n"
        + "".join(f"bank,B{i},Shop,{when},{payment}\n" for i, payment in enumerate(payments)))
    (layout.inbox_drop_dir / "orders/orders.csv").write_text(
        "platform,order_id,merchant,occurred_at,sku_name,amount,currency,status\n"
        + "".join(f"store,S{i},Shop,{when},Product{i},{order}\n" for i, order in enumerate(orders)))
    ingestors.ingest_finance_csv(*store)
    return ingestors.ingest_orders_csv(*store)


@pytest.mark.parametrize(("payments", "orders"), [
    (["25,USD,expense,paid"], ["25,CNY,paid"]),
    (["25,CNY,income,paid"], ["25,CNY,paid"]),
    (["-25,CNY,refund,paid"], ["25,CNY,paid"]),
    (["25,CNY,expense,refunded"], ["25,CNY,paid"]),
    (["25,CNY,expense,paid"], ["25,CNY,cancelled"]),
    (["25,CNY,expense,pending"], ["25,CNY,paid"]),
])
def test_order_links_require_eligible_clearing_and_order(store, payments, orders):
    assert _shop(store, payments, orders)["linked"] == 0
    assert not store[1].execute("SELECT 1 FROM record_links").fetchone()


@pytest.mark.parametrize(("payments", "orders"), [([25, 25], [25]), ([25], [25, 25]),
                                                   ([25], [10, 15, 25]), ([10, 25], [10, 15])])
def test_order_matching_leaves_both_sides_of_ambiguous_links_for_review(store, payments, orders):
    info = _shop(store, [f"{p},CNY,expense,paid" for p in payments],
                 [f"{o},CNY,paid" for o in orders])
    assert info["linked"] == 0 and info["needs_review"] > 0
    assert not store[1].execute("SELECT 1 FROM record_links").fetchone()


def test_combined_order_payment_has_one_consistent_projection_and_cannot_be_reused(store):
    layout, conn, _ = store
    payments = ["25,USD,expense,settled"]
    orders = ["10,USD,paid", "15,USD,paid"]
    assert _shop(store, payments, orders)["linked"] == 2
    assert _shop(store, payments, orders + ["25,USD,paid"])["linked"] == 0
    linked = {r[0] for r in conn.execute("SELECT linked_record_id FROM record_links")}
    def items():
        row = conn.execute("SELECT payload_json FROM records WHERE entity_type='transaction'").fetchone()
        return json.loads(row[0])["enrichment_items"]
    assert len(linked) == 2
    assert {i["order_record_id"] for i in items()} == linked
    assert sum(i["amount_minor"] for i in items()) == 2500
    removed = linked.pop()
    lifecycle.forget_records(layout, conn, record_id=removed)
    assert {i["order_record_id"] for i in items()} == linked
    assert ingestors.link_orders_to_payments(conn) == 0


def test_source_threshold_beats_alias_domain_and_global_fallbacks(store):
    from datetime import datetime, timedelta, timezone

    layout, conn, _ = store
    snapshot = import_module(f"{runtime}.snapshot")
    layout.sources_yaml.write_text(
        "default_sla_hours: 4\nsources:\n  device: {sla_hours: 1}\n  health: {sla_hours: 2}\n"
        "  labs: {sla_hours: 3}\n  skipped: {enabled: false, sla_hours: 1}\n")
    for source in ("device", "other", "medical_labs", "skipped", "misc"):
        db.record_sync_success(conn, source, "custom" if source == "misc" else "health")
    now = datetime.now(timezone.utc) + timedelta(hours=5)
    assert {w["source_id"]: w["sla_hours"] for w in snapshot.check_staleness(conn, layout, now=now)} == {
        "device": 1, "other": 2, "medical_labs": 3, "misc": 4}


@pytest.mark.parametrize("empty", [True, False])
def test_empty_or_duplicate_scans_do_not_advance_the_data_watermark(store, monkeypatch, empty):
    from datetime import datetime, timedelta, timezone

    layout, conn, _ = store
    snapshot = import_module(f"{runtime}.snapshot")
    layout.sources_yaml.write_text("sources:\n  health_jsonl: {sla_hours: 1}\n")
    clock = datetime(2026, 6, 1, tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)
    monkeypatch.setattr(db, "datetime", Clock)
    path = layout.health_dir / "steps.jsonl"
    row = dict(occurred_at=clock.isoformat(), entity_type="step_bucket", steps=500)
    if not empty:
        path.write_text(json.dumps(row) + "\n")
    ingestors.ingest_health_jsonl(*store)
    start = clock
    for _ in range(3):
        clock += timedelta(minutes=35)
        ingestors.ingest_health_jsonl(*store)
    warning, = snapshot.check_staleness(conn, layout, now=clock)
    assert warning["last_success_at"] == warning["last_attempt_at"] == clock.isoformat()
    assert warning["last_data_at"] == (None if empty else start.isoformat())
    assert warning["age_hours"] == 1.8
    row.update(occurred_at=clock.isoformat(), steps=501)
    path.write_text(json.dumps(row) + "\n")
    ingestors.ingest_health_jsonl(*store)
    assert not snapshot.check_staleness(conn, layout, now=clock)


def test_progress_migration_keeps_old_sources_stale_on_first_empty_scan(store):
    layout, conn, _ = store
    with conn:
        conn.execute("DROP VIEW v_sync_progress")
        conn.execute("DROP TABLE source_progress")
        conn.execute("DELETE FROM schema_migrations WHERE version='0005_source_progress'")
        conn.execute("INSERT INTO sync_cursors(source_id,domain,last_success_at) "
                     "VALUES ('health_jsonl','health','2001-01-01T00:00:00+00:00')")
    assert db.apply_migrations(conn) == ["0005_source_progress"]
    ingestors.ingest_health_jsonl(*store)
    snapshot = import_module(f"{runtime}.snapshot")
    warning, = snapshot.check_staleness(conn, layout)
    assert warning["source_id"] == "health_jsonl" and warning["last_data_at"] is None

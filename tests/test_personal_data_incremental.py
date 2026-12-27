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

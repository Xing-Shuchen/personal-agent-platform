"""Offline checks for interrupted synchronization and mutable source data."""

from importlib import import_module
import json

import pytest

runtime = "agents.personal-data-sync.runtime"
db = import_module(f"{runtime}.db")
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

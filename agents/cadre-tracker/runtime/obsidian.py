"""On-demand Obsidian Markdown projector with idempotent anchor replacement & Mermaid graphs (Section 9.3)."""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from itertools import count
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

try:
    from .db import CadreError, FALLEN_STATUSES, _resolve_person_row, query_shockwave
except ImportError:
    from db import CadreError, FALLEN_STATUSES, _resolve_person_row, query_shockwave  # type: ignore[no-redef]

ANCHOR_START = "<!-- PAP:CADRE_GRAPH:START -->"
ANCHOR_END = "<!-- PAP:CADRE_GRAPH:END -->"
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|#\[\]^]+')


def resolve_vault_dir(override: Path | str | None = None) -> Path | None:
    if override is not None:
        val = str(override).strip()
        return Path(val) if val else None
    for env_key in ("OBSIDIAN_VAULT", "PAP_VAULT"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return Path(val)
    return None


def _safe_filename(name: str) -> str:
    cleaned = _UNSAFE_FILENAME.sub("-", name.strip()).strip(".")
    return cleaned or "unnamed"


def _mermaid_node_id(person_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", person_id)


def _mermaid_label(text: str) -> str:
    return text.replace('"', "'").replace("\n", " ")


def render_person_graph_block(
    conn: sqlite3.Connection,
    person_row: sqlite3.Row,
    shockwave: dict[str, Any],
) -> str:
    pid = person_row["person_id"]
    tenures = conn.execute(
        """SELECT t.start_ym, t.end_ym, o.canonical_name, t.role_title, t.role_tier, t.is_concurrent
           FROM tenures t
           JOIN organizations o ON o.org_id = t.org_id
           WHERE t.person_id = ?
           ORDER BY t.start_ym DESC""",
        (pid,),
    ).fetchall()
    edus = conn.execute(
        """SELECT e.start_ym, e.end_ym, o.canonical_name, e.department, e.degree, e.major
           FROM education_records e
           JOIN organizations o ON o.org_id = e.school_org_id
           WHERE e.person_id = ?
           ORDER BY COALESCE(e.start_ym, '') DESC""",
        (pid,),
    ).fetchall()

    lines: list[str] = [
        ANCHOR_START,
        f"## 官员档案：{person_row['name']}",
        "",
        f"- **人物 ID**：`{pid}`",
        f"- **当前状态**：`{person_row['status']}` | **级别**：{person_row['current_rank']}",
        f"- **出生年月**：{person_row['birth_ym'] or '未知'} | **籍贯**：{person_row['native_place'] or '未知'}",
        "",
        "### 时态履历切片",
        "",
        "| 起止年月 | 机构 | 职务 | 层级 | 兼职 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for t in tenures:
        span = f"{t['start_ym']} ~ {t['end_ym'] or '至今'}"
        conc = "是" if t["is_concurrent"] else "否"
        lines.append(f"| {span} | {t['canonical_name']} | {t['role_title']} | {t['role_tier']} | {conc} |")

    if edus:
        lines.extend(["", "### 学缘与党校经历", ""])
        for e in edus:
            span = f"{e['start_ym'] or '?'} ~ {e['end_ym'] or '?'}"
            detail = " ".join(x for x in (e["canonical_name"], e["department"], e["degree"], e["major"]) if x)
            lines.append(f"- `{span}` {detail}")

    # Mermaid relationship graph
    lines.extend(["", "### 关联震荡波图谱", "", "```mermaid", "flowchart LR"])
    subj_node = _mermaid_node_id(pid)
    subj_label = _mermaid_label(f"{person_row['name']} ({person_row['status']})")
    lines.append(f'    {subj_node}["{subj_label}"]')

    styled_fallen: list[str] = []
    styled_anomaly: list[str] = []
    if person_row["status"] in FALLEN_STATUSES:
        styled_fallen.append(subj_node)
    elif person_row["status"] == "anomaly_watch":
        styled_anomaly.append(subj_node)

    associates = (shockwave.get("already_fallen_associates") or [])[:8] + (
        shockwave.get("active_watch_list") or []
    )[:8]
    for assoc in associates:
        anode = _mermaid_node_id(assoc["person_id"])
        alabel = _mermaid_label(f"{assoc['name']} ({assoc['status']})")
        ci = assoc["closeness_index"]
        months = assoc["total_unique_overlap_months"]
        edge_label = _mermaid_label(f"CI {ci} / {months}m")
        lines.append(f'    {subj_node} ---|"{edge_label}"| {anode}["{alabel}"]')
        if assoc["status"] in FALLEN_STATUSES:
            styled_fallen.append(anode)
        elif assoc["status"] == "anomaly_watch":
            styled_anomaly.append(anode)

    for node in dict.fromkeys(styled_fallen):
        lines.append(f"    style {node} fill:#ef4444,color:#ffffff,stroke:#991b1b")
    for node in dict.fromkeys(styled_anomaly):
        lines.append(f"    style {node} fill:#f59e0b,color:#ffffff,stroke:#b45309")

    lines.extend(["```", ANCHOR_END])
    return "\n".join(lines)


_MANAGED_FIELDS = ("name", "status", "current_rank")
_HEADER = re.compile(r"\A---\r?\n(.*?)^---\r?\n", re.MULTILINE | re.DOTALL)


def _owned_note(path: Path, pid: str) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_bytes().decode("utf-8")
        header = _HEADER.match(text)
        if not header or text.count(ANCHOR_START) != 1 or text.count(ANCHOR_END) != 1:
            return None
        fields = yaml.load(header[1], Loader=yaml.BaseLoader)
        if not isinstance(fields, dict) or fields.get("person_id") != pid:
            return None
        if len(re.findall(r"^person_id:", header[1], re.MULTILINE)) != 1:
            return None
        graph = text[header.end():].partition(ANCHOR_START)[2].partition(ANCHOR_END)
        if graph[1] and f"- **人物 ID**：`{pid}`" in graph[0].splitlines():
            return text
    except (UnicodeDecodeError, yaml.YAMLError):
        pass
    return None


def _note_target(conn: sqlite3.Connection, directory: Path, person: Any) -> tuple[Path, str | None]:
    """Reuse a provably owned legacy file, otherwise disambiguate with the stable ID."""
    pid, name = person["person_id"], person["name"]
    stem = _safe_filename(name)
    legacy = directory / f"{stem}.md"
    old = _owned_note(legacy, pid)
    if old is not None:
        return legacy, old
    qualified = f"{stem}--{_safe_filename(pid)}"
    for n in count(1):
        target = directory / (f"{qualified}.md" if n == 1 else f"{qualified}-{n}.md")
        if not os.path.lexists(target):
            if n == 1 and not os.path.lexists(legacy):
                total = conn.execute("SELECT count(*) FROM persons WHERE name = ?", (name,)).fetchone()[0]
                if total == 1:
                    return legacy, None
            return target, None
        old = _owned_note(target, pid)
        if old is not None:
            return target, old


def _write_note(path: Path, old: str | None, text: str) -> None:
    fd, name = tempfile.mkstemp(prefix=".cadre-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
        if old is None:
            os.link(name, path)
        else:
            if path.is_symlink() or path.read_bytes() != old.encode("utf-8"):
                raise CadreError(f"Note changed during projection: {path.name}")
            os.chmod(name, path.stat().st_mode & 0o777)
            os.replace(name, path)
    except FileExistsError as exc:
        raise CadreError(f"Note created during projection: {path.name}") from exc
    finally:
        Path(name).unlink(missing_ok=True)


def _render_note(old: str | None, person: sqlite3.Row, block: str) -> str:
    fields = {k: person[k] for k in ("person_id", *_MANAGED_FIELDS)}
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if old is None:
        fields.update(updated_at=now, tags=["cadre-graph", "person"])
        header = yaml.safe_dump(fields, allow_unicode=True, sort_keys=False)
        footer = "\n\n## 个人研判笔记\n\n<!-- 此区域由用户维护，系统刷新时永不覆盖 -->\n"
        return f"---\n{header}---\n{block}{footer}"

    # Only touch generated keys and the single graph. Preserve handwritten bytes,
    # including custom metadata, comments and the original line endings.
    header = _HEADER.match(old)
    assert header is not None
    newline = "\r\n" if old.startswith("---\r\n") else "\n"
    prefix = old[:header.end()]
    before, _, rest = old[header.end():].partition(ANCHOR_START)
    after = rest.partition(ANCHOR_END)[2]
    body = before + block.replace("\n", newline) + after

    # Replace top-level YAML values by span. A nested status, the spelling
    # of a quoted key, or an inline user comment is not part of our edit.
    source = header[1]
    pairs = yaml.compose(source, Loader=yaml.BaseLoader).value
    managed = {}
    for key, value in pairs:
        if key.value not in (*_MANAGED_FIELDS, "updated_at"):
            continue
        if key.value in managed or not isinstance(value, yaml.ScalarNode):
            raise CadreError(f"Ambiguous managed property: {key.value}")
        managed[key.value] = value

    changed = {key: fields[key] for key in _MANAGED_FIELDS
               if key not in managed or managed[key].value != str(fields[key])}
    if not changed and "updated_at" in managed and prefix + body == old:
        return old
    changed["updated_at"] = now
    edits = []
    for key, value in changed.items():
        line = yaml.safe_dump({key: value}, allow_unicode=True, width=10_000).rstrip().replace("\n", newline)
        if key not in managed:
            source += line + newline
            continue
        node = managed[key]
        start, end = node.start_mark.index, node.end_mark.index
        replacement = line.split(": ", 1)[1]
        if start == end:
            replacement = " " + replacement
        if source[start:end].endswith("\n"):
            replacement += newline
        edits.append((start, end, replacement))
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    return old[:header.start(1)] + source + old[header.end(1):header.end()] + body


def project_person_note(
    conn: sqlite3.Connection,
    person: str,
    *,
    vault_dir: Path | str | None = None,
    top_k: int = 15,
) -> dict[str, Any]:
    """Project one ID to its own file in Cadre-Graph/People, preserving manual notes."""
    vault = resolve_vault_dir(vault_dir)
    if vault is None:
        return {"skipped": True, "reason": "OBSIDIAN_VAULT / PAP_VAULT not configured"}

    prow = _resolve_person_row(conn, person)
    sw = query_shockwave(conn, prow["person_id"], top_k=top_k)
    block = render_person_graph_block(conn, prow, sw)

    people_dir = vault / "Cadre-Graph" / "People"
    people_dir.mkdir(parents=True, exist_ok=True)
    target_path, old = _note_target(conn, people_dir, prow)
    new = _render_note(old, prow, block)
    if new != old:
        _write_note(target_path, old, new)
    return {
        "skipped": False, "path": str(target_path),
        "person_id": prow["person_id"], "updated": new != old,
    }


def write_shockwave_brief(
    conn: sqlite3.Connection,
    person: str,
    event_title: str,
    *,
    vault_dir: Path | str | None = None,
    event_date: str | None = None,
    top_k: int = 20,
) -> dict[str, Any]:
    """Write ${VAULT}/Cadre-Graph/Briefs/YYYY-MM-DD-<事件简题>.md."""
    vault = resolve_vault_dir(vault_dir)
    if vault is None:
        return {"skipped": True, "reason": "OBSIDIAN_VAULT / PAP_VAULT not configured"}

    prow = _resolve_person_row(conn, person)
    sw = query_shockwave(conn, prow["person_id"], top_k=top_k)
    day = event_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    briefs_dir = vault / "Cadre-Graph" / "Briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    target_path = briefs_dir / f"{day}-{_safe_filename(event_title)}.md"

    def link(row: Any, *, table: bool = False) -> str:
        path, _ = _note_target(conn, vault / "Cadre-Graph" / "People", row)
        sep = "\\|" if table else "|"
        return f"[[Cadre-Graph/People/{path.stem}{sep}{row['name']}]]"

    lines = [
        "---",
        f"date: {day}",
        f"subject_person_id: {prow['person_id']}",
        f"subject_name: {prow['name']}",
        f"subject_status: {prow['status']}",
        "tags: [cadre-graph, shockwave-brief]",
        "---",
        "",
        f"# 【政经人事异动与关联快报】{event_title}",
        "",
        f"- **涉事官员**：{link(prow)}（`{prow['status']}`，{prow['current_rank']}）",
        "",
        "## 一、历史已爆雷关联人（反向溯源）",
        "",
    ]
    if sw["already_fallen_associates"]:
        lines.append("| 姓名 | 状态 | 紧密度指数 (CI) | 共事月数 | 学缘关系 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in sw["already_fallen_associates"]:
            edu = "、".join(item["edu_relations"]) or "-"
            lines.append(
                f"| {link(item, table=True)} | `{item['status']}` | {item['closeness_index']} | {item['total_unique_overlap_months']} | {edu} |"
            )
    else:
        lines.append("暂无库内已落马高关联人员。")

    lines.extend(["", "## 二、现役高危观察名单（前瞻预警）", ""])
    lines.append("> 注：客观共事、上下级辖属与学缘交集仅反映历史履历相关性，不构成涉案结论。")
    lines.append("")
    if sw["active_watch_list"]:
        lines.append("| 姓名 | 级别 | 紧密度指数 (CI) | 共事月数 | 学缘关系 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for item in sw["active_watch_list"]:
            edu = "、".join(item["edu_relations"]) or "-"
            lines.append(
                f"| {link(item, table=True)} | {item['current_rank']} | {item['closeness_index']} | {item['total_unique_overlap_months']} | {edu} |"
            )
    else:
        lines.append("暂无库内现役高关联人员。")

    target_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"skipped": False, "path": str(target_path), "person_id": prow["person_id"]}

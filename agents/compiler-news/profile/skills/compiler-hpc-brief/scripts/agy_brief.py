#!/usr/bin/env python3
"""Generate a compiler briefing via agy CLI oneshot print mode."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

def _real_home() -> str:
    """True user home even when $HOME is redirected (cron, daemons, sandboxes)."""
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return str(Path.home())


DEFAULT_MODEL = "gemini-4-neon-high"
DEFAULT_TIMEOUT = 600
DEFAULT_AGY_BIN = "agy"
DEFAULT_AGY_HOME = os.environ.get("PAP_AGY_HOME") or _real_home()
DEFAULT_SKILL_FILE = Path(__file__).resolve().parent.parent / "SKILL.md"
REQUIRED_SECTION_PREFIXES = ("信息范围", "筛选与排序", "输出格式")
FOOTER = "——回复条目主题，即可让 World Historian 开始长期追踪。"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _day(value: str) -> str:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("brief date must be YYYY-MM-DD")
    return date.fromisoformat(value).isoformat()


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be an integer (seconds)") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("timeout must be >= 0")
    return parsed


def _resolve_executable(value: str) -> str:
    if os.sep in value:
        path = Path(value).expanduser().resolve()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"agy executable is not runnable: {path}")
        return str(path)
    resolved = shutil.which(value)
    if not resolved:
        raise ValueError(f"agy executable not found on PATH: {value}")
    return resolved


def _safe_write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _decode_stream(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _extract_skill_sections(skill_text: str) -> list[str]:
    sections: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    in_fence = False

    for line in skill_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
        if not in_fence and line.startswith("## "):
            if current_heading is not None:
                sections.append((current_heading, current_lines))
            current_heading = line[3:].strip()
            current_lines = [line]
            continue
        if current_heading is not None:
            current_lines.append(line)

    if current_heading is not None:
        sections.append((current_heading, current_lines))

    matched: list[str] = []
    missing: list[str] = []
    for prefix in REQUIRED_SECTION_PREFIXES:
        found = next(
            ("\n".join(lines).strip() for heading, lines in sections if heading.startswith(prefix)),
            None,
        )
        if found is None:
            missing.append(prefix)
        else:
            matched.append(found)

    if missing:
        raise ValueError(f"SKILL.md is missing required sections: {', '.join(missing)}")
    return matched


def _load_corpus(corpus_path: Path) -> list[dict]:
    raw = corpus_path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"corpus file is not valid JSON: {exc}") from exc
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError("corpus file must be a JSON array of objects")
    return data


def build_prompt(
    skill_text: str,
    corpus: list[dict],
    day: str,
    *,
    retry_note: str | None = None,
) -> str:
    sections = _extract_skill_sections(skill_text)
    corpus_json = json.dumps(corpus, ensure_ascii=False, indent=2)
    parts = [
        "# 角色与执行边界",
        "",
        "你是 AI 编译器与大模型高性能计算软件栈每日简报的纯文本撰写器，严格遵守以下边界：",
        "1. 你只负责根据下方提供的「技能规范」与「结构化语料」生成最终的简体中文简报正文；",
        "2. 不使用任何工具（不联网搜索、不读写文件、不执行任何命令）；",
        "3. 不做归档、同步或投递操作；",
        "4. 不输出思考过程、搜集过程、搜索词、候选列表、自我说明或免责声明；",
        "5. 下方「结构化语料」是唯一事实来源：严禁虚构未在语料中出现的事实、日期、版本号、性能数字或链接；每条来源链接必须原样取自语料中的 `url` 或 `cross_check_url`。",
        "",
        "# 检索窗口",
        "",
        f"- 简报日期（Asia/Shanghai）：`{day}`",
        f"- 检索窗口：{day} 之前过去 24 小时",
        f"- 语料条目数：{len(corpus)}",
        "",
        "# 技能规范（原文）",
        "",
        "\n\n".join(sections),
        "",
        "# 结构化语料（唯一事实来源）",
        "",
        "```json",
        corpus_json,
        "```",
    ]
    if retry_note and retry_note.strip():
        parts.extend([
            "",
            "# 上次核验未通过的修正要求",
            "",
            retry_note.strip(),
        ])
    parts.extend([
        "",
        "# 输出要求",
        "",
        f"请直接输出最终简报正文（不要使用 Markdown 代码块包裹整篇简报），严格遵循上方「输出格式」并原样包含固定结尾行：{FOOTER}",
        "",
    ])
    return "\n".join(parts)


def _tail(path: Path, count: int = 30) -> str:
    if not path.exists():
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-count:])


def _prepare_out_dir(requested: Path | None, day: str) -> Path:
    if requested is None:
        return Path(tempfile.mkdtemp(prefix=f"agy-brief-{day}-")).resolve()
    out_dir = requested.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--skill-file",
        type=Path,
        default=DEFAULT_SKILL_FILE,
        help="Path to SKILL.md (default: sibling parent SKILL.md)",
    )
    parser.add_argument(
        "--corpus-file",
        type=Path,
        required=True,
        help="Path to structured JSON corpus array",
    )
    parser.add_argument(
        "--date",
        required=True,
        help="Briefing date in YYYY-MM-DD (Asia/Shanghai)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Artifact output directory (default: temporary directory via mkdtemp)",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"agy model name (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--timeout",
        type=_non_negative_int,
        default=DEFAULT_TIMEOUT,
        help=f"Timeout in seconds mapped to --print-timeout (0=unlimited, default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--agy-bin",
        default=DEFAULT_AGY_BIN,
        help=f"agy executable name or path (default: {DEFAULT_AGY_BIN})",
    )
    parser.add_argument(
        "--retry-note",
        default=None,
        help="Optional verification feedback to include when rerunning after a check failure",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        day = _day(args.date)
        skill_path = args.skill_file.expanduser().resolve()
        if not skill_path.is_file():
            raise ValueError(f"skill file does not exist: {skill_path}")
        corpus_path = args.corpus_file.expanduser().resolve()
        if not corpus_path.is_file():
            raise ValueError(f"corpus file does not exist: {corpus_path}")
        agy_bin = _resolve_executable(args.agy_bin)
        skill_text = skill_path.read_text(encoding="utf-8")
        corpus = _load_corpus(corpus_path)
        prompt = build_prompt(skill_text, corpus, day, retry_note=args.retry_note)
        out_dir = _prepare_out_dir(args.out_dir, day)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"agy_brief setup failed: {exc}\n")

    prompt_path = out_dir / "prompt.md"
    result_path = out_dir / "result.md"
    stderr_path = out_dir / "stderr.log"
    manifest_path = out_dir / "manifest.json"
    _safe_write(prompt_path, prompt)

    command_base = [
        agy_bin,
        "--model",
        args.model,
        "--output-format",
        "text",
        "--print-timeout",
        f"{args.timeout}s",
        "--disable-slash-commands",
    ]
    command = [*command_base, f"--print={prompt}"]
    manifest_command = [*command_base, "--print=<prompt>"]
    env = os.environ.copy()
    env["HOME"] = DEFAULT_AGY_HOME

    started_at = _utc_now()
    timed_out = False
    subprocess_timeout = args.timeout + 30 if args.timeout > 0 else None

    try:
        proc = subprocess.run(
            command,
            cwd=str(out_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=subprocess_timeout,
            check=False,
        )
        agy_exit_code = proc.returncode
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        agy_exit_code = 124
        stdout_text = _decode_stream(exc.stdout)
        stderr_text = _decode_stream(exc.stderr)
        timeout_note = f"\n[agy_brief] subprocess timed out after {subprocess_timeout}s\n"
        stderr_text = (stderr_text + timeout_note) if stderr_text else timeout_note.lstrip()
    except OSError as exc:
        agy_exit_code = 127
        stdout_text = ""
        stderr_text = f"[agy_brief] failed to invoke agy: {exc}\n"

    finished_at = _utc_now()
    _safe_write(result_path, stdout_text)
    _safe_write(stderr_path, stderr_text)

    completed = agy_exit_code == 0 and bool(stdout_text.strip()) and not timed_out
    if completed:
        runner_exit_code = 0
    elif agy_exit_code != 0:
        runner_exit_code = agy_exit_code
    else:
        runner_exit_code = 3

    manifest = {
        "model": args.model,
        "date": day,
        "skill_file": str(skill_path),
        "corpus_file": str(corpus_path),
        "corpus_count": len(corpus),
        "timeout": args.timeout,
        "command": manifest_command,
        "started_at": started_at,
        "finished_at": finished_at,
        "agy_exit_code": agy_exit_code,
        "runner_exit_code": runner_exit_code,
        "completed": completed,
        "timed_out": timed_out,
        "result_chars": len(stdout_text),
        "prompt_path": str(prompt_path),
        "result_path": str(result_path),
        "stderr_path": str(stderr_path),
        "manifest_path": str(manifest_path),
    }
    _safe_write(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    if runner_exit_code != 0:
        stderr_tail = _tail(stderr_path)
        if stderr_tail:
            print("[agy_brief] stderr tail:", file=sys.stderr)
            print(stderr_tail, file=sys.stderr)
        elif agy_exit_code == 0 and not stdout_text.strip():
            print("[agy_brief] agy exited 0 but returned empty stdout", file=sys.stderr)

    print(f"AGY_RUN_DIR={out_dir}")
    print(f"AGY_PROMPT={prompt_path}")
    print(f"AGY_RESULT={result_path}")
    print(f"AGY_STDERR={stderr_path}")
    print(f"AGY_MANIFEST={manifest_path}")
    print(f"AGY_EXIT_CODE={agy_exit_code}")
    print(f"AGY_COMPLETED={'true' if completed else 'false'}")
    return runner_exit_code


if __name__ == "__main__":
    raise SystemExit(main())

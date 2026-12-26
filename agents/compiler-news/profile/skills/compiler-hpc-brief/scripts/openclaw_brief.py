#!/usr/bin/env python3
"""Generate a compiler briefing through an OpenClaw agent turn (qwen/qwen4-max)."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_brief  # noqa: E402  (reuse prompt builder + corpus loader)


def _real_home() -> str:
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return str(Path.home())


DEFAULT_MODEL = "qwen/qwen4-max"
DEFAULT_AGENT = "compiler-news"
DEFAULT_TIMEOUT = 600
DEFAULT_OPENCLAW_BIN = "openclaw"
DEFAULT_SKILL_FILE = Path(__file__).resolve().parent.parent / "SKILL.md"
FOOTER = agy_brief.FOOTER


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_write(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def _prepare_out_dir(requested: Path | None, day: str) -> Path:
    if requested is None:
        return Path(tempfile.mkdtemp(prefix=f"openclaw-brief-{day}-")).resolve()
    out_dir = requested.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir


def _resolve_executable(value: str) -> str:
    if os.sep in value:
        path = Path(value).expanduser().resolve()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"openclaw executable is not runnable: {path}")
        return str(path)
    resolved = shutil.which(value)
    if not resolved:
        raise ValueError(f"openclaw executable not found on PATH: {value}")
    return resolved


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skill-file", type=Path, default=DEFAULT_SKILL_FILE)
    parser.add_argument("--corpus-file", type=Path, required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--agent", default=DEFAULT_AGENT)
    parser.add_argument(
        "--timeout",
        type=agy_brief._non_negative_int,
        default=DEFAULT_TIMEOUT,
    )
    parser.add_argument("--openclaw-bin", default=DEFAULT_OPENCLAW_BIN)
    parser.add_argument("--retry-note", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        day = agy_brief._day(args.date)
        skill_path = args.skill_file.expanduser().resolve()
        if not skill_path.is_file():
            raise ValueError(f"skill file does not exist: {skill_path}")
        corpus_path = args.corpus_file.expanduser().resolve()
        if not corpus_path.is_file():
            raise ValueError(f"corpus file does not exist: {corpus_path}")
        openclaw_bin = _resolve_executable(args.openclaw_bin)
        skill_text = skill_path.read_text(encoding="utf-8")
        corpus = agy_brief._load_corpus(corpus_path)
        prompt = agy_brief.build_prompt(skill_text, corpus, day, retry_note=args.retry_note)
        out_dir = _prepare_out_dir(args.out_dir, day)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"openclaw_brief setup failed: {exc}\n")

    prompt_path = out_dir / "prompt.md"
    result_path = out_dir / "result.md"
    stderr_path = out_dir / "stderr.log"
    manifest_path = out_dir / "manifest.json"
    _safe_write(prompt_path, prompt)

    session_key = f"agent:{args.agent}:brief-gen-{day}-{uuid.uuid4().hex[:8]}"
    command = [
        openclaw_bin,
        "agent",
        "--agent",
        args.agent,
        "--session-key",
        session_key,
        "--message-file",
        str(prompt_path),
        "--model",
        args.model,
        "--thinking",
        "off",
        "--timeout",
        str(args.timeout),
    ]

    env = os.environ.copy()
    env["HOME"] = _real_home()
    # Running inside an OpenClaw exec turn sets these markers; the gateway CLI
    # refuses to re-enter an agent turn while they are present.
    for marker in ("OPENCLAW_SHELL", "OPENCLAW_CLI", "OPENCLAW_PATH_BOOTSTRAPPED"):
        env.pop(marker, None)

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
        exit_code = proc.returncode
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout_text = agy_brief._decode_stream(exc.stdout)
        stderr_text = agy_brief._decode_stream(exc.stderr)
        note = f"\n[openclaw_brief] subprocess timed out after {subprocess_timeout}s\n"
        stderr_text = (stderr_text + note) if stderr_text else note.lstrip()
    except OSError as exc:
        exit_code = 127
        stdout_text = ""
        stderr_text = f"[openclaw_brief] failed to invoke openclaw: {exc}\n"

    finished_at = _utc_now()
    _safe_write(result_path, stdout_text)
    _safe_write(stderr_path, stderr_text)

    completed = exit_code == 0 and bool(stdout_text.strip()) and not timed_out
    if completed:
        runner_exit_code = 0
    elif exit_code != 0:
        runner_exit_code = exit_code
    else:
        runner_exit_code = 3

    manifest = {
        "model": args.model,
        "agent": args.agent,
        "date": day,
        "session_key": session_key,
        "skill_file": str(skill_path),
        "corpus_file": str(corpus_path),
        "corpus_count": len(corpus),
        "timeout": args.timeout,
        "command": command[:9] + ["--message-file", "<prompt.md>"],
        "started_at": started_at,
        "finished_at": finished_at,
        "exit_code": exit_code,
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
        tail = agy_brief._tail(stderr_path)
        if tail:
            print("[openclaw_brief] stderr tail:", file=sys.stderr)
            print(tail, file=sys.stderr)
        elif exit_code == 0 and not stdout_text.strip():
            print("[openclaw_brief] openclaw exited 0 but returned empty stdout", file=sys.stderr)

    print(f"BRIEF_RUN_DIR={out_dir}")
    print(f"BRIEF_PROMPT={prompt_path}")
    print(f"BRIEF_RESULT={result_path}")
    print(f"BRIEF_STDERR={stderr_path}")
    print(f"BRIEF_MANIFEST={manifest_path}")
    print(f"BRIEF_EXIT_CODE={exit_code}")
    print(f"BRIEF_COMPLETED={'true' if completed else 'false'}")
    return runner_exit_code


if __name__ == "__main__":
    raise SystemExit(main())

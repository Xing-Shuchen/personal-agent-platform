"""Check declared prerequisites without executing a runner or opening input data."""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from .spec import ProactiveJob


_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z_0-9]*)(?::-([^$\{\}]+))?\}")


def valid_requirement(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        return False
    if any(char in value for char in ("\x00", "\r", "\n", "\t")) or value.startswith("~"):
        return False
    return "$" not in _VARIABLE.sub("", value)


@dataclass(frozen=True)
class Readiness:
    missing: tuple[str, ...] = ()

    @property
    def status(self) -> str:
        return "unconfigured" if self.missing else "ready"

    def describe(self) -> str:
        return self.status + (" (" + ", ".join(self.missing) + ")" if self.missing else "")


def check_job(root: Path, job: ProactiveJob, *, env: Mapping[str, str] | None = None) -> Readiness:
    """Evaluate paths relative to the same working directory as command jobs.

    Diagnostics always refer to the declaration, never expanded environment values.
    """
    root = root.resolve()
    variables = dict(os.environ if env is None else env, PAP_ROOT=str(root))
    missing = [f"env={key}" for key in job.requires_env if not variables.get(key, "").strip()]

    def expand(match: re.Match[str]) -> str:
        key, default = match.groups()
        value = variables.get(key) or default
        if value is None or not value.strip():
            raise KeyError(key)
        return value

    def available(kind: str, raw: str, *, expand_vars: bool = True) -> bool:
        try:
            value = _VARIABLE.sub(expand, raw) if expand_vars else raw
            path = root / value
            if kind == "file":
                return path.is_file() and os.access(path, os.R_OK)
            if kind == "dir":
                return path.is_dir() and os.access(path, os.R_OK | os.X_OK)
            if "/" in value:
                return path.is_file() and os.access(path, os.X_OK)
            # Relative PATH entries also resolve from the command's cwd.
            search = os.pathsep.join(str(root / item) for item in os.get_exec_path(variables))
            return shutil.which(value, path=search) is not None
        except (KeyError, OSError, ValueError):
            return False

    # argv is passed literally to exec. Only declaration fields expand variables.
    if job.runner == "command" and job.command and not available("command", job.command[0], expand_vars=False):
        missing.append("command=" + job.command[0])
    for kind, requirements in (("command", job.requires_commands), ("file", job.requires_files),
                               ("dir", job.requires_dirs)):
        for template in requirements:
            if not available(kind, template):
                missing.append(f"{kind}={template}")
    return Readiness(tuple(dict.fromkeys(missing)))

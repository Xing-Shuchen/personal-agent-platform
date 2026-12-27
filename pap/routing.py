"""Routing shared by schedule previews, invocation and scheduled delivery."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

from .spec import ProactiveJob
from .usage import session_key


@dataclass(frozen=True)
class JobRoute:
    session: str
    delivery: str
    channel: str | None = None
    account: str | None = None
    target: str | None = None
    fixed_channel: str | None = None
    fixed_account: str | None = None

    @property
    def outbound(self) -> bool:
        return self.delivery == "user-home"

    @property
    def status(self) -> str:
        if not self.outbound:
            return "local"
        return "configured" if self.channel and self.account and self.target else "unconfigured"

    def session_key(self, agent_id: str, run_id: str) -> str:
        if self.session != "isolated":
            raise ValueError("this runner has no OpenClaw session")
        return session_key(agent_id, run_id)

    def envelope(self, *, deferred: bool = False) -> dict[str, str | None]:
        # Deferred jobs retain their recipient and explicit overrides. Global
        # channel/account defaults are read at first claim, as for older rows.
        return {
            "target": self.target,
            "channel": self.fixed_channel if deferred else self.channel,
            "account": self.fixed_account if deferred else self.account,
        }


def resolve_route(
    job: ProactiveJob | None = None, *, target: str | None = None,
    channel: str | None = None, account: str | None = None,
    env: Mapping[str, str] | None = None,
) -> JobRoute:
    """Resolve a declared job or the deployment defaults. Only tick sends output."""
    env = os.environ if env is None else env
    if job and (job.attach_to_session or job.delivery not in ("local", "user-home")):
        raise ValueError("unsupported job session or delivery mode")
    session = "isolated" if not job or job.runner == "openclaw" else "none"
    if job and job.delivery == "local":
        return JobRoute(session, "local")

    def first(*values: str | None) -> str | None:
        return next((value.strip() for value in values if value and value.strip()), None)

    fixed_channel = first(job.delivery_channel if job else None)
    fixed_account = first(job.delivery_account if job else None)
    return JobRoute(
        session, "user-home",
        first(fixed_channel, channel, env.get("PAP_OPENCLAW_CHANNEL")),
        first(fixed_account, account, env.get("PAP_OPENCLAW_ACCOUNT")),
        first(job.delivery_target if job else None, target, env.get("PAP_OPENCLAW_DELIVERY_TARGET")),
        fixed_channel, fixed_account,
    )

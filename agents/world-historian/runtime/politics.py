"""Optional political discovery lanes on top of the Chronicle feed pipeline."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import yaml

import ccporg


def load_watch(root: Path) -> dict:
    path = root / "var/config/world-historian-politics.yaml"
    if not path.is_file():
        return {}
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for domain, name, alias, tier in config.get("committees", []):
        if not re.fullmatch(r"[a-z-]+\.(senate|house)\.gov", domain) or not all((name, alias, tier)):
            raise ValueError(f"Invalid committee watch: {domain}")
    return config


def watch_sources(config, hour):
    """Spread requests over four hourly batches. The lookback covers missed ticks."""
    def source(label, query, chinese=False):
        region = ("zh-CN", "CN", "CN:zh-Hans") if chinese else ("en-US", "US", "US:en")
        params = urlencode(dict(q=query + " when:3d", hl=region[0], gl=region[1], ceid=region[2]))
        return dict(name="politics/" + label, kind="rss",
                    url="https://news.google.com/rss/search?" + params)

    batch = config.get("committees", [])[hour % 4::4]
    for domain, name, _, _ in batch:
        yield source(domain, f"site:{domain}")
    if batch:
        people = " OR ".join(f'"{name}"' for _, name, _, _ in batch)
        yield source(f"members-{hour % 4}", people)
    if config.get("cadres"):
        if hour in (6, 12, 18) and config.get("ccporg", True):
            yield dict(name=ccporg.PUBLISHER, kind="json", url=ccporg.URL)
        lanes = (
            ("地方人事", "site:district.ce.cn (任前公示 OR 履新 OR 任免)"),
            ("党政任免", "site:renshi.people.com.cn (任免 OR 当选 OR 任职)"),
            ("纪律处分", "site:ccdi.gov.cn (中管干部 OR 开除党籍)"),
            ("职务犯罪", "site:spp.gov.cn (提起公诉 OR 决定逮捕)"),
        )
        yield source(*lanes[hour % len(lanes)], chinese=True)
        if hour % 2:
            yield source("任免", "site:news.cn 国务院任免国家工作人员", True)
        else:
            yield source("中管干部", "中管干部 OR 省部级 OR 中央纪委国家监委网站讯", True)


ACTIONS = {
    "立法": r"introduces? |legislation|appropriations bill|rider[s]?\b|提出法案|拨款法案",
    "传票": r"subpoena|传票",
    "审议表决": r"mark[ -]?up|votes? to|advances? |passes |通过法案|表决",
    "听证": r"hearing|testif|听证",
    "提名": r"nominat|confirmat|提名",
    "监督调查": r"oversight|investigat|demands? |letter|requests? |致函|质询|调查",
    "跨党派": r"bipartisan|跨党派|两党",
    "首席议员": r"ranking member|首席议员",
    "两院": r"bicameral|两院",
    "人事": r"incoming chair|to (?:lead|chair)|elected chair|主席|履新|任免|被查|双开|处分|开除党籍",
}
CADRE = re.compile(
    r"中管干部|国务院任免|省部级|省级领导干部|副省长|省委书记|省委常委|副部长|"
    r"省政协.{0,4}副主席|省人大常委会.{0,4}副主任|中央纪委国家监委网站讯"
)
PERSONNEL = re.compile(r"任前公示|拟任|逮捕|任免|履新|任职|当选|出任|免去|被查|双开|处分|开除|调查|审查|宣判|公诉|落马")


def candidates(conn, config, hours, limit=12):
    """Search the full time window, independent of the generic recent-feed cap."""
    if not config:
        return []
    people = []
    for domain, name, alias, tier in config.get("committees", []):
        surname = re.escape(name.split()[-1])
        pattern = re.compile(rf"\b{re.escape(name)}\b|{re.escape(alias)}|"
                             rf"\b(?:senator|rep\.|sen\.|chair(?:man|woman)?|ranking member) +{surname}\b", re.I)
        people.append((domain, name, tier, pattern))
    cutoff = datetime.now(timezone.utc).timestamp() - hours * 3600
    hits = []
    for row in conn.execute("""
        SELECT id, title, publisher, canonical_url, published_at, fetched_at, metadata_json, unixepoch(published_at) AS published_ts
        FROM sources WHERE source_kind='rss' AND unixepoch(fetched_at) >= ?
        ORDER BY published_at DESC, fetched_at DESC, id
    """, (cutoff,)):
        title = row["title"]
        publisher = row["publisher"] or ""
        indexed = publisher == ccporg.PUBLISHER
        # The index only gives a calendar day. Keep it if that day overlaps
        # the window, including notices first collected the next morning.
        published = row["published_ts"]
        if published is not None and published + (86399 if indexed else 0) < cutoff:
            continue
        targets = []
        for domain, name, tier, pattern in people:
            scoped = publisher == "politics/" + domain
            named = bool(pattern.search(title)) or (scoped and bool(re.search(
                rf"\b{re.escape(name.split()[-1])}\b", title, re.I)))
            if scoped or named:
                targets.append(dict(committee=domain, watch=name, tier=tier, named=named))
        domestic = config.get("cadres") and (
            indexed or (CADRE.search(title) and PERSONNEL.search(title))
        )
        if not targets and not domestic:
            continue
        actions = [key for key, pattern in ACTIONS.items() if re.search(pattern, title, re.I)]
        if indexed:
            actions = ["人事"]
        named = any(t["named"] for t in targets)
        official = any(publisher == "politics/" + t["committee"] for t in targets)
        if not actions and not (official and named) and not domestic:
            continue
        score = int(named) + 2 * int(bool(domestic)) + 3 * len(actions)
        if len({t["committee"].split(".")[-2] for t in targets}) > 1:
            score += 2
        hit = dict(row, targets=targets, signals=actions)
        hit.pop("published_ts")
        metadata = hit.pop("metadata_json")
        if indexed:
            hit["ccporg"] = json.loads(metadata)["ccporg"]
            hit["signals"] = [hit["ccporg"]["type"], "待核原文"]
        hits.append((score, hit))
    hits.sort(key=lambda pair: -pair[0])
    unique = {}
    for _, hit in hits:
        headline = hit["title"].rsplit(" - ", 1)[0].casefold()
        unique.setdefault(headline, hit)
    return list(unique.values())[:limit]

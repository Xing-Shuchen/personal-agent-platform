"""Read the public Organization Department Plaza index as unverified leads."""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

URL = "https://ccporg.org/events.json"
FLOW_URL = "https://ccporg.org/tiaokuai.json"
PUBLISHER = "politics/组织部广场"
CHINA = timezone(timedelta(hours=8))
STAGES = ("任前公示", "任职", "被查", "处分", "司法")
SENIOR = {"副部", "正部", "副國", "正國", "副国", "正国"}


def valid_link(value):
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
        return url.scheme in ("https", "http") and bool(url.hostname) and not url.username
    except ValueError:
        return False


def events(text, *, since=None, today=None, senior=False, invalid=None):
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("schema") != "diorama-events-v1" or not isinstance(data.get("events"), list):
        raise ValueError("Unexpected CCPOrg events schema")
    today = today or datetime.now(CHINA).date()
    rows = []
    def skip(reason):
        if invalid is not None:
            invalid[reason] = invalid.get(reason, 0) + 1

    for item in data["events"]:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str)
                                                for k in ("date", "name", "type", "rank")):
            skip("required_fields")
            continue
        if any(k in item and not isinstance(item[k], str)
               for k in ("title", "office", "region", "prev", "new", "from")):
            skip("text_fields")
            continue
        try:
            day = date.fromisoformat(item["date"])
        except ValueError:
            skip("date")
            continue
        if day > today or (since and day < since) or (senior and item["rank"] not in SENIOR):
            continue
        if not item["name"].strip() or item["type"] not in STAGES:
            skip("name_or_type")
            continue
        links = [item.get("url")]
        if isinstance(item.get("sources"), list):
            links.extend(s.get("url") for s in item["sources"] if isinstance(s, dict))
        links = list(dict.fromkeys(link for link in links if valid_link(link)))
        if not links:
            skip("links")
            continue
        row = {key: item[key] for key in (
            "id", "pid", "date", "name", "type", "rank", "region", "prev", "prevStart",
            "new", "from", "office", "title", "pending",
        ) if isinstance(item.get(key), (str, int))}
        rows.append(dict(row, links=links))
    return sorted(rows, key=lambda r: r["date"], reverse=True)


def feed_entries(text, *, today=None, invalid=None):
    today = today or datetime.now(CHINA).date()
    rows = events(text, since=today - timedelta(days=6), today=today, senior=True, invalid=invalid)
    return [
        dict(title=f"【{r['type']}·待核】{r['name']}｜{r.get('title') or r.get('office', '')}",
             link=r["links"][0], published=r["date"] + "T00:00:00+08:00",
             summary=r.get("title", ""), ccporg=r)
        for r in rows
    ]


def with_flows(rows, text):
    """Join by event ID only. Missing classifications must remain unknown."""
    flows = json.loads(text).get("flows")
    if not isinstance(flows, dict):
        raise ValueError("Unexpected CCPOrg flow schema")
    result = []
    for row in rows:
        flow = flows.get(str(row.get("id")))
        if row["type"] != "任职" or not isinstance(flow, dict):
            result.append(row)
            continue
        if flow.get("f") == "dup":
            continue
        result.append(dict(row, flow={k: flow.get(k) for k in ("f", "src", "dst")}))
    return result


def lookup(rows, query="", stage=None):
    fields = ("name", "pid", "region", "prev", "new", "from", "office", "title")
    matches = []
    for row in rows:
        if stage and row["type"] != stage:
            continue
        values = [row.get(key) for key in fields]
        flow = row.get("flow", {})
        for side in ("src", "dst"):
            unit = flow.get(side)
            if isinstance(unit, dict):
                values.extend(unit.values())
        if any(query in value for value in values if isinstance(value, str)):
            matches.append(row)
    return matches


if __name__ == "__main__":
    from feeds import fetch_feed

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query", nargs="?", default="", help="姓名、地区、职位或站内人物 ID")
    parser.add_argument("--stage", choices=STAGES)
    parser.add_argument("--flows", action="store_true", help="关联条块流向，排除站方标注的重复任职")
    parser.add_argument("--senior", action="store_true")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    rows = events(fetch_feed(URL, timeout=30), senior=args.senior)
    if args.flows:
        rows = with_flows(rows, fetch_feed(FLOW_URL))
    matches = lookup(rows, args.query, args.stage)
    print(json.dumps(dict(index=URL, verified=False, count=len(matches),
                          events=matches[:max(0, args.limit)]), ensure_ascii=False, indent=2))

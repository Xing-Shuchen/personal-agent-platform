"""Tests for deterministic RSS/Atom ingestion."""

import json
from pathlib import Path

from conftest import load_runtime_module

db = load_runtime_module("db")
feeds = load_runtime_module("feeds")

RSS_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Example Feed</title>
<item><title>First story</title><link>https://example.test/1</link>
  <pubDate>Mon, 31 Aug 2026 08:00:00 +0800</pubDate>
  <description>Alpha</description></item>
<item><title>Second story</title><link>https://example.test/2</link>
  <pubDate>Mon, 31 Aug 2026 09:00:00 +0800</pubDate>
  <description>Beta</description></item>
</channel></rss>"""

ATOM_SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>Atom Feed</title>
<entry><title>Atom story</title>
  <link href="https://example.test/atom-1"/>
  <published>2026-08-31T09:30:00+08:00</published>
  <summary>Gamma</summary></entry>
</feed>"""


def fresh(tmp_path: Path):
    conn = db.connect(tmp_path / "chronicle.sqlite")
    db.migrate(conn)
    return conn


def test_parse_rss_and_atom_entries():
    rss = feeds.parse_feed(RSS_SAMPLE)
    assert [e["link"] for e in rss] == ["https://example.test/1",
                                        "https://example.test/2"]
    assert rss[0]["title"] == "First story"
    assert rss[0]["published"] is not None
    atom = feeds.parse_feed(ATOM_SAMPLE)
    assert atom[0]["link"] == "https://example.test/atom-1"
    assert atom[0]["title"] == "Atom story"


def test_ingest_is_idempotent_and_revisions_get_new_rows(tmp_path):
    conn = fresh(tmp_path)
    first = feeds.ingest_feed(conn, feed_name="Example",
                              feed_url="https://example.test/feed",
                              fetch=lambda url: RSS_SAMPLE)
    assert first["added"] == 2 and first["error"] is None
    second = feeds.ingest_feed(conn, feed_name="Example",
                               feed_url="https://example.test/feed",
                               fetch=lambda url: RSS_SAMPLE)
    assert second["added"] == 0  # same content → idempotent
    assert db.stats(conn)["sources"] == 2

    # Same URL, revised title → different hash → new row, no overwrite.
    revised = RSS_SAMPLE.replace("First story", "First story (updated)")
    third = feeds.ingest_feed(conn, feed_name="Example",
                              feed_url="https://example.test/feed",
                              fetch=lambda url: revised)
    assert third["added"] == 1
    titles = [r["title"] for r in conn.execute("SELECT title FROM sources")]
    assert "First story" in titles and "First story (updated)" in titles


def test_feed_failure_is_isolated(tmp_path):
    conn = fresh(tmp_path)

    def boom(url):
        raise OSError("network down")

    result = feeds.ingest_feed(conn, feed_name="Broken",
                               feed_url="https://broken.test/rss", fetch=boom)
    assert result["added"] == 0 and "network down" in result["error"]
    assert db.stats(conn)["sources"] == 0  # nothing half-written


def test_recent_sources_window(tmp_path):
    conn = fresh(tmp_path)
    feeds.ingest_feed(conn, feed_name="Example",
                      feed_url="https://example.test/feed",
                      fetch=lambda url: RSS_SAMPLE)
    recent = feeds.recent_sources(conn, hours=24)
    assert len(recent) == 2
    assert all(r["source_kind"] == "rss" for r in recent)
    assert feeds.recent_sources(conn, hours=0) == []


def test_ingest_all_uses_configured_sources(tmp_path, monkeypatch):
    # Isolate the machine-local watchlist merge: repo_root must not leak the
    # real var/config/world-historian-sources.yaml into a tmp-config test.
    monkeypatch.setattr(feeds, "repo_root", lambda: tmp_path)
    conn = fresh(tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(
        "sources:\n"
        "  - {name: A, kind: rss, url: 'https://a.test/feed'}\n"
        "  - {name: B, kind: wechat, note: no url use}\n"
        "  - {name: C, kind: site, url: 'https://c.test/'}\n",
        encoding="utf-8")
    assert feeds.configured_rss_sources(config) == [
        {"name": "A", "kind": "rss", "url": "https://a.test/feed"}]
    calls = []

    def fake_fetch(url):
        calls.append(url)
        return RSS_SAMPLE

    original = feeds.ingest_feed
    def spy_ingest(conn_arg, *, feed_name, feed_url, fetch=None, max_entries=30):
        return original(conn_arg, feed_name=feed_name, feed_url=feed_url,
                        fetch=fake_fetch, max_entries=max_entries)
    feeds.ingest_feed = spy_ingest
    try:
        result = feeds.ingest_all(conn, config_path=config)
    finally:
        feeds.ingest_feed = original
    assert calls == ["https://a.test/feed"]  # wechat/site filtered out
    assert result["sources_checked"] == 1
    assert result["entries_added"] == 2
    publishers = {r["publisher"] for r in conn.execute(
        "SELECT publisher FROM sources")}
    assert publishers == {"A"}


def test_configured_rss_sources_merges_local_watchlist(tmp_path, monkeypatch):
    monkeypatch.setattr(feeds, "repo_root", lambda: tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(
        "sources:\n"
        "  - {name: A, kind: rss, url: 'https://a.test/feed'}\n",
        encoding="utf-8")
    local = tmp_path / "var" / "config" / "world-historian-sources.yaml"
    local.parent.mkdir(parents=True)
    local.write_text(
        "sources:\n"
        "  - {name: A-local, kind: rss, url: 'https://a.test/feed'}\n"
        "  - {name: D, kind: rss, url: 'https://d.test/feed'}\n"
        "  - {name: E, kind: wechat, note: skipped}\n",
        encoding="utf-8")
    # URL dedupe keeps the profile entry; local-only rss sources are added;
    # non-rss entries are filtered on both sides.
    assert feeds.configured_rss_sources(config) == [
        {"name": "A", "kind": "rss", "url": "https://a.test/feed"},
        {"name": "D", "kind": "rss", "url": "https://d.test/feed"}]


def test_ingested_source_ids_match_store_bundle_scheme(tmp_path):
    conn = fresh(tmp_path)
    feeds.ingest_feed(conn, feed_name="Example",
                      feed_url="https://example.test/feed",
                      fetch=lambda url: RSS_SAMPLE)
    row = conn.execute(
        "SELECT id, canonical_url, title, published_at, content_hash "
        "FROM sources LIMIT 1").fetchone()
    assert row["id"].startswith("src_")
    # Pin the real cross-path invariant: the row id must be exactly the stable id
    # store_bundle derives from (url, published_at, content_hash), so a bundle
    # describing the same article collapses onto the RSS-ingested row whenever
    # it carries the identical published_at and content_hash.
    assert row["content_hash"] == feeds._content_hash(
        row["title"], row["canonical_url"], row["published_at"])
    assert row["id"] == db.stable_id(
        "src", row["canonical_url"], row["published_at"], row["content_hash"])


def test_metadata_json_carries_summary(tmp_path):
    conn = fresh(tmp_path)
    feeds.ingest_feed(conn, feed_name="Example",
                      feed_url="https://example.test/feed",
                      fetch=lambda url: RSS_SAMPLE)
    meta = json.loads(conn.execute(
        "SELECT metadata_json FROM sources LIMIT 1").fetchone()[0])
    assert meta["feed"] == "Example"
    assert meta["summary"] in ("Alpha", "Beta")


def test_political_watch_rotates_and_requires_local_opt_in(tmp_path):
    politics = feeds.politics
    assert list(politics.watch_sources(politics.load_watch(tmp_path), 0)) == []
    rows = [[f"{letter}.house.gov", f"Jane {letter}", "简", "A"] for letter in "abcde"]
    watch = {"committees": rows, "cadres": True}
    batches = [list(politics.watch_sources(watch, hour)) for hour in range(4)]
    names = [s["name"] for batch in batches for s in batch]
    for domain, *_ in rows:
        assert names.count("politics/" + domain) == 1
    assert names.count("politics/任免") == names.count("politics/中管干部") == 2
    assert all(any("members-" in s["name"] for s in batch) for batch in batches)


def test_political_leads_distinguish_actor_from_committee(tmp_path):
    conn = fresh(tmp_path)
    cfg = {"committees": [
        ["banking.senate.gov", "Elizabeth Warren", "沃伦", "A"],
        ["financialservices.house.gov", "Maxine Waters", "沃特斯", "A"],
    ], "cadres": True}
    for i, (publisher, title) in enumerate([
        ("politics/banking.senate.gov", "Hearing on consumer loans"),
        ("Wire", "Elizabeth Warren and Maxine Waters request bipartisan hearing"),
        ("Wire", "Water levels in Warren County"),
        ("Wire", "Elizabeth Warren and Maxine Waters request bipartisan hearing - Outlet"),
        ("politics/中管干部", "某县局长接受纪律审查和监察调查"),
        ("Wire", "国务院任免国家工作人员"),
    ]):
        xml = f"<rss><channel><item><title>{title}</title><link>https://example.org/{i}</link></item></channel></rss>"
        for expected in (1, 0):
            result = feeds.ingest_feed(conn, feed_name=publisher, feed_url="test",
                                       fetch=lambda url: xml)
            assert result["added"] == expected
    results = feeds.politics.candidates(conn, cfg, 24)
    assert len(results) == 3
    assert [t["named"] for t in results[0]["targets"]] == [True, True]
    assert "跨党派" in results[0]["signals"]
    assert not next(r for r in results if r["title"].startswith("Hearing"))["targets"][0]["named"]
    assert feeds.politics.candidates(conn, cfg, 0) == []


def test_ccporg_schedule_and_local_opt_out():
    watch = feeds.politics.watch_sources
    index = feeds.ccporg.URL
    assert [h for h in range(24) if any(s["url"] == index for s in watch({"cadres": True}, h))] == [6, 12, 18]
    assert not any(s["url"] == index for s in watch({"cadres": True, "ccporg": False}, 6))
    assert not list(watch({}, 6))
    urls = [s["url"] for h in range(4) for s in watch({"cadres": True}, h)]
    for domain in ("district.ce.cn", "renshi.people.com.cn", "ccdi.gov.cn", "spp.gov.cn"):
        assert sum(domain in url for url in urls) == 1


def test_ccporg_discovery_and_replay(tmp_path):
    from datetime import datetime, timedelta

    index = feeds.ccporg
    conn = fresh(tmp_path)
    today = datetime.now(index.CHINA).date()
    event = dict(id=1, date=str(today), type="任前公示", rank="副部", name="甲某",
                 title="多人任前公示", prev="甲省某厅厅长", new="乙省副省长候选人",
                 pending=True, url="https://example.test/notice")
    rows = [event, dict(event, id=2, name="乙某"), dict(event, rank="正廳", name="丙某"),
            dict(event, date=str(today - timedelta(days=7))), dict(event, date="invalid"),
            dict(event, url="javascript:bad"), dict(event, date=str(today + timedelta(days=1)))]
    data = dict(schema="diorama-events-v1", events=rows)

    def ingest():
        return feeds.ingest_feed(conn, feed_name=index.PUBLISHER, feed_url=index.URL,
                                 fetch=lambda _: json.dumps(data))

    assert ingest()["added"] == 2
    event["sources"] = [{"url": event["url"]}, {"url": "https://example.test/extra"}]
    assert ingest()["added"] == 0
    hits = feeds.politics.candidates(conn, {"cadres": True}, 48)
    assert len(hits) == 2
    lead = next(h for h in hits if h["ccporg"]["id"] == 1)
    assert lead["signals"] == ["任前公示", "待核原文"]
    assert lead["ccporg"]["links"] == [event["url"], "https://example.test/extra"]
    assert lead["ccporg"]["pending"] is True
    assert lead["canonical_url"] == event["url"]
    parsed = index.events(json.dumps(data))
    assert len(index.lookup(parsed, "甲省", "任前公示")) == 4
    assert not index.lookup(parsed, "乙省", "任职")
    assert len(index.lookup(parsed, "丙某")) == 1
    data["schema"] = "unknown"
    assert "schema" in ingest()["error"]


def test_ccporg_flows_join_by_event_only():
    index = feeds.ccporg
    rows = [dict(name="同名", id=i, type="任职") for i in range(3)]
    flows = {"0": dict(f="跨塊", src={"province": "甲省"}, dst={"province": "乙省"}),
             "1": dict(f="dup")}
    joined = index.with_flows(rows, json.dumps(dict(flows=flows)))
    assert [r["id"] for r in joined] == [0, 2]
    assert index.lookup(joined, "乙省") == [joined[0]]
    assert "flow" not in joined[1]

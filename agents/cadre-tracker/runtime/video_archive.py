"""Private, reviewed YouTube transcript archive for the cadre tracker."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import db, video_ocr
else:
    import db
    import video_ocr


def video_id(value):
    url = urlsplit(value)
    if url.hostname == "youtu.be":
        value = url.path.strip("/")
    elif url.hostname in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        value = parse_qs(url.query).get("v", [""])[0] if url.path == "/watch" else url.path.split("/")[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        raise ValueError("Expected a YouTube URL or video ID")
    return value


def private(path):
    path = path.resolve()
    vaults = (os.getenv("PAP_VAULT"), os.getenv("OBSIDIAN_VAULT"))
    if any(v and path.is_relative_to(Path(v).expanduser().resolve()) for v in vaults) or any(
        (parent / ".obsidian").exists() for parent in (path, *path.parents)
    ):
        raise ValueError("Video archive cannot be inside an Obsidian vault")
    return path


def write(path, content):
    private(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    private(tmp)
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def parse_track(data):
    rows = []
    for event in data["events"]:
        text = " ".join("".join(s.get("utf8", "") for s in event.get("segs", [])).split())
        if not text or not event.get("dDurationMs"):
            continue
        start = event["tStartMs"]
        end = start + event["dDurationMs"]
        if rows and rows[-1]["end"] >= start and rows[-1]["text"] == text:
            rows[-1]["end"] = max(end, rows[-1]["end"])
        else:
            rows.append(dict(start=start, end=end, text=text))
    return rows


def prepare(folder, vid, band):
    raw = folder / "raw.json"
    if raw.exists() and not band:
        return audit(read(raw))
    # The ignored, deployment-owned adapter downloads and decodes on the GPU
    # host. Never fall back to local inference when that host is unavailable.
    adapter = db.REPO_ROOT / "var" / "config" / "cadre-video-remote"
    if adapter.is_file():
        subprocess.run([str(adapter), vid, *map(str, band or [])], cwd=folder,
                       stdout=subprocess.DEVNULL, check=True)
        if read(folder / "metadata.json")["id"] != vid:
            raise ValueError("Unexpected remote video ID")
        if not band:
            for track in sorted(folder.glob("source.*.json3")):
                rows = parse_track(read(track))
                if rows:
                    write(raw, dump(dict(method="youtube-json3/" + track.name[7:-6], rows=rows)))
                    return audit(read(raw))
        if not raw.exists():
            raise ValueError("Remote extraction returned no usable subtitles")
        return audit(read(raw))
    executable = shutil.which("yt-dlp") or str(Path.home()/".local/bin/yt-dlp")
    base = [executable, "--ignore-config", "--no-playlist", "--js-runtimes", "node",
            "--no-progress", "-o", "source.%(ext)s", "https://www.youtube.com/watch?v="+vid]
    meta = folder / "metadata.json"
    if not meta.exists():
        output = subprocess.check_output(base + [
            "--skip-download", "--write-subs", "--write-auto-subs", "--sub-format", "json3",
            "--sub-langs", "zh-Hans,zh-CN,zh,zh-Hant,zh-TW,zh-orig,cmn,cmn-orig",
            "--print", "%(.{id,title,channel,upload_date,duration})j",
        ], cwd=folder, text=True)
        info = json.loads(output.strip().splitlines()[-1])
        if info["id"] != vid:
            raise ValueError("Unexpected video ID")
        write(meta, dump(info))
    for lang in ("zh-Hans", "zh-CN", "zh", "zh-Hant", "zh-TW", "zh-orig", "cmn", "cmn-orig"):
        track = folder / f"source.{lang}.json3"
        if track.is_file() and not band:
            rows = parse_track(read(track))
            if rows:
                write(raw, dump(dict(method="youtube-json3/"+lang, rows=rows)))
                return audit(read(raw))
    video = folder / "source.mp4"
    if not video.exists():
        subprocess.run(base + ["-f", "bv[height=480][ext=mp4]/bv[height<=720][ext=mp4]/b[ext=mp4]"],
                       cwd=folder, check=True, stdout=subprocess.DEVNULL)
    if not band:
        for t in (5, int(read(meta)["duration"] / 2)):
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(t), "-i", str(video),
                            "-frames:v", "1", str(folder / f"sample-{t}.png")], check=True)
        return {"status": "inspect_samples_then_supply_band", "folder": str(folder)}
    rows = video_ocr.recognize(video, *band)
    if raw.exists():
        previous = hashlib.sha256(raw.read_bytes()).hexdigest()[:16]
        write(folder / f"raw-{previous}.json", raw.read_text(encoding="utf-8"))
    write(raw, dump(dict(method="RapidOCR/5fps", band=band, rows=rows)))
    return audit(read(raw))


def audit(raw):
    rows = raw["rows"]
    return dict(method=raw["method"], cues=len(rows),
                gaps_ms=[[a["end"], b["start"]] for a, b in zip(rows, rows[1:])
                         if b["start"]-a["end"] >= 1000],
                check_ms=[r["start"] for r in rows if r.get("score", 1) < .96])


def clean(raw, review, duration):
    fixes = review.get("corrections", {})
    if not set(fixes).issubset({str(x["start"]) for x in raw["rows"]}):
        raise ValueError("Correction timestamp missing from original")
    corrected = []
    used = set()
    for item in raw["rows"]:
        key = str(item["start"])
        if key in fixes:
            if key in used:
                raise ValueError(f"ambiguous original timestamp: {key}")
            item = dict(item, text=fixes[key])
            used.add(key)
        corrected.append(item)
    rows = []
    for item in sorted(corrected + review.get("insert", []), key=lambda x: x["start"]):
        start, end = item["start"], item["end"]
        text = " ".join(item["text"].split())
        if not 0 <= start < end <= duration + 2000:
            raise ValueError("Invalid timestamp")
        if not text:
            raise ValueError("Empty caption")
        if rows and rows[-1]["text"] == text and start-rows[-1]["end"] <= 1500:
            rows[-1]["end"] = max(end, rows[-1]["end"])
        else:
            rows.append(dict(item, text=text))
    if not rows:
        raise ValueError("Empty archive")
    return rows


def stamp(ms):
    sec, ms = divmod(ms, 1000)
    return f"{sec//3600:02}:{sec//60%60:02}:{sec%60:02},{ms:03}"


def export(folder, info, raw, review, rows):
    srt = "".join(f"{n}\n{stamp(r['start'])} --> {stamp(r['end'])}\n{r['text']}\n\n"
                  for n, r in enumerate(rows, 1))
    write(folder/"captions.srt", srt)
    lines = [info["title"], f"{info['channel']} · {info.get('upload_date','')} · {raw['method']}",
             "https://youtu.be/"+info["id"], "视频评论，未经事实核验。时间为字幕出现位置。", ""]
    lines.extend(review.get("notes", []))
    chapters = iter(review.get("chapters", []))
    chapter = next(chapters, None)
    last = -30000
    for r in rows:
        if chapter and r["start"] >= chapter[0]*1000:
            lines.extend(["", "◆ "+chapter[1]])
            chapter = next(chapters, None)
            last = -30000
        if r["start"]-last >= 30000:
            last = r["start"]
            lines.extend(["", "["+stamp(last)[:8]+"]"])
        lines[-1] += " " + r["text"]
    write(folder/"transcript.txt", "\n".join(lines)+"\n")


FORMATS = ("captions.srt", "transcript.txt")


@contextmanager
def _archive_lock(conn, folder):
    if conn.in_transaction:
        raise ValueError("Archive publication requires an idle connection")
    with private(folder / ".archive.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _switch(folder, name, target):
    link = folder / name
    if link.is_symlink() and os.readlink(link) == target:
        return
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        pointer = Path(tmp) / name
        pointer.symlink_to(target)
        os.replace(pointer, link)


def _publish(folder, stage, digest):
    """Only the final .current symlink switches both public filenames."""
    versions = private(folder / ".exports")
    versions.mkdir(mode=0o700, exist_ok=True)
    version = versions / digest
    if not version.exists():
        stage.rename(version)
    elif not all((version / f).is_file() and (version / f).read_bytes() == (stage / f).read_bytes()
                 for f in FORMATS):
        # A damaged cache must not prevent restoration from committed cues.
        version = versions / stage.name
        stage.rename(version)
    if not os.path.lexists(folder / ".current") and all((folder / f).is_file() for f in FORMATS):
        # Upgrade legacy flat exports without exposing one new and one old file.
        legacy = Path(tempfile.mkdtemp(dir=versions, prefix="legacy-"))
        for name in FORMATS:
            os.link(folder / name, legacy / name)
        _switch(folder, ".current", str(legacy.relative_to(folder)))
    for name in FORMATS:
        _switch(folder, name, ".current/" + name)
    _switch(folder, ".current", str(version.relative_to(folder)))


def _finish_export(conn, folder, stage, digest):
    _publish(folder, stage, digest)
    with conn:
        conn.execute("DELETE FROM pending_video_exports WHERE video_id=? AND digest=?", (folder.name, digest))


def _recover_locked(conn, folder):
    source = conn.execute(
        """SELECT s.* FROM video_sources s JOIN pending_video_exports p USING(video_id,digest)
           WHERE s.video_id=?""", (folder.name,)).fetchone()
    if not source:
        return False
    rows = [dict(start=r[0], end=r[1], text=r[2]) for r in conn.execute(
        "SELECT start_ms,end_ms,body FROM video_cues WHERE video_id=? ORDER BY seq", (folder.name,))]
    info = dict(id=folder.name, channel=source["channel"], title=source["title"],
                upload_date=source["published"] or "")
    with tempfile.TemporaryDirectory(dir=folder, prefix=".stage-") as tmp:
        export(Path(tmp), info, source, json.loads(source["review_json"]), rows)
        _finish_export(conn, folder, Path(tmp), source["digest"])
    return True


def recover_export(conn, folder):
    """Retry an interrupted publication without depending on mutable source files."""
    with _archive_lock(conn, folder):
        return _recover_locked(conn, folder)


def archive(conn, folder):
    folder = private(folder)
    with _archive_lock(conn, folder):
        _recover_locked(conn, folder)
        info, raw = read(folder/"metadata.json"), read(folder/"raw.json")
        vid = video_id(info["id"])
        if folder.name != vid:
            raise ValueError("Archive ID mismatch")
        review = read(folder/"review.json") if (folder/"review.json").exists() else {}
        duration = round(info["duration"]*1000)
        rows = clean(raw, review, duration)
        digest = hashlib.sha256(dump([info, raw, review, rows]).encode()).hexdigest()
        with tempfile.TemporaryDirectory(dir=folder, prefix=".stage-") as tmp:
            export(Path(tmp), info, raw, review, rows)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                old = conn.execute("SELECT digest FROM video_sources WHERE video_id=?", (vid,)).fetchone()
                if not old or old[0] != digest:
                    conn.execute("DELETE FROM video_sources WHERE video_id=?", (vid,))
                    conn.execute("""INSERT INTO video_sources
                        (video_id,title,channel,published,duration_ms,method,digest,review_json)
                        VALUES (?,?,?,?,?,?,?,?)""", (vid, info["title"], info["channel"], info.get("upload_date"),
                                                     duration, raw["method"], digest, dump(review)))
                    conn.executemany("INSERT INTO video_cues VALUES (?,?,?,?,?,?)",
                                     [(vid, i, r["start"], r["end"], r["text"], r.get("score"))
                                      for i, r in enumerate(rows, 1)])
                conn.execute("INSERT INTO pending_video_exports VALUES (?,?)", (vid, digest))
            _finish_export(conn, folder, Path(tmp), digest)
        return dict(folder=str(folder), cues=len(rows), characters=sum(len(r["text"]) for r in rows),
                    unchanged=bool(old and old[0] == digest))


def search(conn, term, limit):
    hits = conn.execute("""SELECT s.title,s.channel,s.video_id,c.start_ms,c.body,
        (SELECT body FROM video_cues p WHERE p.video_id=c.video_id AND p.seq=c.seq-1) AS preceding,
        (SELECT body FROM video_cues n WHERE n.video_id=c.video_id AND n.seq=c.seq+1) AS following
        FROM video_cues c JOIN video_sources s USING(video_id)
        WHERE instr(c.body,?) ORDER BY s.published DESC,c.seq LIMIT ?""", (term, limit))
    return [dict(row, url=f"https://youtu.be/{row['video_id']}?t={row['start_ms']//1000}",
                 verified=False) for row in hits]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "archive", "recover", "search", "list"))
    parser.add_argument("value", nargs="?")
    parser.add_argument("--band", nargs=2, type=int, metavar=("TOP", "BOTTOM"))
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    if args.action != "list" and not args.value:
        parser.error("Missing URL, ID or keyword")
    path = private(db.default_db_path())
    if args.action in ("prepare", "archive", "recover"):
        vid = video_id(args.value)
        folder = private(path.parent/"video-archive"/vid)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.action == "prepare":
            print(dump(dict(prepare(folder, vid, args.band), folder=str(folder))))
            return
    conn = db.connect(path, readonly=args.action not in ("archive", "recover"))
    try:
        if args.action in ("archive", "recover"):
            db.migrate(conn)
            result = archive(conn, folder) if args.action == "archive" else {"recovered": recover_export(conn, folder)}
        elif args.action == "search":
            result = search(conn, args.value, args.limit)
        else:
            result = [dict(r) for r in conn.execute(
                "SELECT video_id,title,channel,published,method FROM video_sources ORDER BY published DESC")]
        print(dump(result))
    finally:
        conn.close()


if __name__ == "__main__":
    main()

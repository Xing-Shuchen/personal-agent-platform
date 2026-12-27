"""Build private, local reading copies and return opaque search hits."""
import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path

if __package__:
    from . import db
else:
    import db


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def clock(ms):
    return f'{ms//60000:02}:{ms//1000%60:02}'


def substance(s):
    return re.sub(r'[\s，。？、]', '', s)


def render(item, cues, marked, code):
    review = json.loads(item['review_json'])
    intro = [item['title'], f"{code}  ·  {item['channel']}  ·  {item['published']}  ·  {clock(item['duration_ms'])}",
             'https://youtu.be/' + item['video_id'], item['method'],
             '自动补标点、分段，可能有误。以下为视频评论，未经独立核实。', *review.get('notes', [])]
    chapters = iter(review.get('chapters', []))
    chapter = next(chapters, None)
    sections = []
    paragraph = ''
    prev = -1
    sparse = '画面字幕摘录' in ''.join(intro)
    if len(cues) != len(marked):
        raise ValueError(code)
    for (start, end, raw), text in zip(cues, marked):
        if substance(text) != substance(raw):
            raise ValueError(code)
        cut = chapter and start >= chapter[0]*1000
        if paragraph and ((cut and not chapter[1].startswith(("本段关键词", "第"))) or sparse or start-prev >= 4500 or
                          (len(paragraph) >= 105 and paragraph.endswith(('。','？','！','?','!'))) or
                          (len(paragraph) >= 220 and paragraph.endswith(('，','；'))) or len(paragraph)>350):
            sections.append(paragraph)
            paragraph = ''
        if cut and not paragraph:
            sections.append('◆ '+clock(start)+'  '+chapter[1])
            chapter = next(chapters, None)
        if not paragraph:
            paragraph = '['+clock(start)+']  '
        elif paragraph[-1:].isascii() and paragraph[-1:].isalnum() and text[:1].isascii() and text[:1].isalnum():
            paragraph += ' '
        paragraph += raw if sparse else text
        prev = end
    if paragraph:
        sections.append(paragraph)
    return '\n'.join(intro)+'\n\n'+'\n\n'.join(sections)+'\n'


def build(conn, dest, cache):
    records = {}
    links = []
    missing = 0
    for item in conn.execute('SELECT * FROM video_sources ORDER BY published DESC, video_id'):
        vid = item['video_id']
        code = 'M'+hashlib.sha256(vid.encode()).hexdigest()[:7].upper()
        if code in records:
            raise ValueError('code collision')
        src = cache/(item['digest']+'.json')
        if not src.exists():
            missing += 1
            continue
        cues = conn.execute('SELECT start_ms,end_ms,body FROM video_cues WHERE video_id=? ORDER BY seq',(vid,)).fetchall()
        txt = render(item, cues, json.loads(src.read_text()), code)
        edits = cache.parent/'proofs'/(item['digest']+'.json')
        if edits.is_file():
            for old, new in json.loads(edits.read_text()).items():
                if substance(old) != substance(new):
                    raise ValueError('punctuation only')
                txt = txt.replace(old, new)
        if not (dest/(code+'.txt')).exists() or (dest/(code+'.txt')).read_text()!=txt:
            save(dest/(code+'.txt'), txt)
        records[code] = [vid, item['published'], item['title']]
        links.append(f'<li><small>{code} · {item["published"]} · {clock(item["duration_ms"])}</small><br><a href="{code}.txt">{html.escape(item["title"])}</a></li>')
    save(dest/'index.json', json.dumps(records, ensure_ascii=False, indent=1))
    save(dest/'目录.txt', '\n\n'.join(f'{k}  {d}  {t}' for k,(_,d,t) in records.items())+'\n')
    save(dest/'目录.html', '''<!doctype html><html lang="zh"><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>视频阅读室</title>
<style>body{max-width:46rem;margin:auto;padding:5vw;background:#fbf8f0;color:#233735;font:18px/1.65 system-ui}input{width:96%;font:inherit;padding:.5em}ul{padding:0;list-style:none}li{border-bottom:1px solid #ddd5bf;padding:1em 0}small{color:#756247}a{color:#12564f;text-decoration:none}a:hover{text-decoration:underline}</style>
<h1>视频阅读室</h1><p>本地阅读版 · 自动标点，观点待核</p><input placeholder="按标题、日期或编号筛选" aria-label="筛选"><p id=count></p><ul>'''+''.join(links)+'''</ul>
<script>const q=document.querySelector('input');q.oninput=()=>{let n=0;for(const e of document.querySelectorAll('li')){e.hidden=!q.value.trim().toLowerCase().split(/\\s+/).every(w=>e.textContent.toLowerCase().includes(w));if(!e.hidden)n++}document.querySelector('#count').textContent=n+' 篇'};q.oninput()</script></html>''')
    print(json.dumps(dict(ready=len(records), awaiting_punctuation=missing)))


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument('action',choices=['build','find','check'])
    p.add_argument('query',nargs='?',default='')
    args = p.parse_args()
    database = db.default_db_path().resolve()
    root = database.parent/'video-archive'
    dest = root/'阅读版'
    dest.mkdir(mode=0o700,exist_ok=True)
    conn = sqlite3.connect(database.as_uri()+'?mode=ro',uri=True)
    conn.row_factory = sqlite3.Row
    if args.action=='build':
        build(conn,dest,root/'.batch'/'marked')
        return
    records=json.loads((dest/'index.json').read_text())
    hits=[]
    words=args.query.casefold().split()
    for code,(vid,date,title) in records.items():
        if args.action=='check':
            if args.query != code or not re.fullmatch('M[A-F0-9]{7}',code):
                continue
        elif not words or len(words)>8 or len(args.query)>120:
            break
        path=dest/(code+'.txt')
        if path.is_symlink() or not path.is_file():
            continue
        if args.action=='find':
            content=substance(path.read_text().casefold())
            if not all(w in content for w in words):
                continue
        if not re.fullmatch('M[A-F0-9]{7}', code):
            continue
        if not re.fullmatch('[0-9]{8}',date or ''):
            date = None
        hits.append((sum(w in title.casefold() for w in words),code,date))
    hits.sort(key=lambda x:-x[0])
    print(json.dumps([{'id':code,'date':date} for _,code,date in hits[:8]]))


if __name__=='__main__':
    main()

#!/usr/bin/env python3
"""subtitles/*/audio_ja.srt を走査して subtitles/index.json と共有用ページ v/<id>/index.html を生成する。

標準ライブラリのみ。YouTube動画ID（11文字）以外のフォルダは無視する。
既存の index.json にある title / added は保持する。

使い方:  python3 scripts/build_index.py          # 新規分だけoEmbedでタイトル取得
         python3 scripts/build_index.py --offline  # ネットワークなし（タイトル未取得はIDのまま）
"""
import html
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUBS = ROOT / "subtitles"
INDEX = SUBS / "index.json"
SHARE = ROOT / "v"
BASE_URL = "https://kyohei-horikawa.github.io/yt-translate-subtitles"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
TIME_RE = re.compile(r"\d+:\d+:\d+[,.]\d+\s*-->\s*\d+:\d+:\d+[,.]\d+")


def count_cues(path):
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    return len(TIME_RE.findall(text))


def added_date(path):
    """最初にコミットされた日（なければファイル更新日）。"""
    try:
        out = subprocess.run(
            ["git", "log", "--diff-filter=A", "--format=%as", "--", str(path.relative_to(ROOT))],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.split()
        if out:
            return out[-1]
    except Exception:
        pass
    return datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()


def fetch_title(vid):
    url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode(
        {"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"})
    for _ in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as r:
                return json.load(r).get("title") or None
        except Exception:
            time.sleep(1)
    return None


def share_page(vid, title, cues):
    t = html.escape(title, quote=True)
    desc = html.escape(f"日本語字幕つきで観られます（{cues}行）。インストール不要。", quote=True)
    watch = f"{BASE_URL}/watch.html?v={vid}"
    img = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t} - 日本語字幕</title>
<meta name="robots" content="noindex">
<meta property="og:type" content="video.other">
<meta property="og:title" content="{t}">
<meta property="og:description" content="{desc}">
<meta property="og:image" content="{img}">
<meta property="og:url" content="{BASE_URL}/v/{vid}/">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{t}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{img}">
<meta http-equiv="refresh" content="0;url=../../watch.html?v={vid}">
<link rel="canonical" href="{watch}">
</head><body><p><a href="../../watch.html?v={vid}">日本語字幕つきで観る</a></p>
<script>location.replace("../../watch.html?v={vid}"+location.hash);</script></body></html>
"""


def main():
    offline = "--offline" in sys.argv
    old = {}
    if INDEX.exists():
        try:
            for v in json.loads(INDEX.read_text(encoding="utf-8")).get("videos", []):
                old[v["id"]] = v
        except Exception:
            pass

    videos = []
    for d in sorted(SUBS.iterdir()):
        srt = d / "audio_ja.srt"
        if not (d.is_dir() and ID_RE.match(d.name) and srt.exists()):
            continue
        vid = d.name
        prev = old.get(vid, {})
        title = prev.get("title")
        if not title or title == vid:
            title = (None if offline else fetch_title(vid)) or title or vid
        videos.append({
            "id": vid,
            "title": title,
            "added": prev.get("added") or added_date(srt),
            "cues": count_cues(srt),
        })
        if title == vid:
            print(f"warn: タイトル取得できず（IDのまま）: {vid}", file=sys.stderr)

    videos.sort(key=lambda v: (v["added"], v["id"]), reverse=True)
    INDEX.write_text(json.dumps({"updated": date.today().isoformat(), "videos": videos},
                                ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    for v in videos:
        p = SHARE / v["id"] / "index.html"
        p.parent.mkdir(parents=True, exist_ok=True)
        content = share_page(v["id"], v["title"], v["cues"])
        if not p.exists() or p.read_text(encoding="utf-8") != content:
            p.write_text(content, encoding="utf-8")
    print(f"{len(videos)} videos -> {INDEX.relative_to(ROOT)}")


if __name__ == "__main__":
    main()

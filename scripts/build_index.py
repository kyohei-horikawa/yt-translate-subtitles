#!/usr/bin/env python3
"""subtitles/*/audio_ja.srt を走査して subtitles/index.json と共有用ページ v/<id>/index.html を生成する。

標準ライブラリのみ（HTTPS 取得で urllib が失敗する環境では curl にフォールバック）。
YouTube動画ID（11文字）以外のフォルダは無視する。
既存の index.json にある title / added は保持する。

タグ:
- channel: YouTube oEmbed の author_name
- group / members: scripts/tags_dict.json の別名辞書を使い、タイトル・チャンネル名・概要欄
  （scripts/meta_cache.json にキャッシュ）に根拠がある場合だけ付与する（メンバーはハングル・フルネームで統一）。
- subtitles/tags_override.json に書いた内容が自動判定より最優先。

使い方:
  python3 scripts/build_index.py                # 新規分だけタイトル・チャンネル・概要欄を取得し、新規分のX投稿用リンクを出力
  python3 scripts/build_index.py --offline      # ネットワークなし（キャッシュのみ）
  python3 scripts/build_index.py --refresh-meta # チャンネル名・概要欄を全件取り直す
  python3 scripts/build_index.py <ID> [<ID>...] # 指定した動画IDのX投稿用リンクを出力（--share <ID> も可）
"""
import argparse
import html
import json
import re
import shutil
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
CONFIG = ROOT / "scripts" / "site_config.json"
TAGS_DICT = ROOT / "scripts" / "tags_dict.json"
META_CACHE = ROOT / "scripts" / "meta_cache.json"
OVERRIDE = SUBS / "tags_override.json"


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


_cfg = load_json(CONFIG, {})
BASE_URL = str(_cfg.get("base_url", "")).rstrip("/")
SITE_NAME = _cfg.get("site_name", "yt-translate")
WATCH_PATH = str(_cfg.get("watch_path", "watch.html")).lstrip("/")
OG_IMAGE_TEMPLATE = _cfg.get("og_image_template", "https://i.ytimg.com/vi/{id}/hqdefault.jpg")

ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
TIME_RE = re.compile(r"\d+:\d+:\d+[,.]\d+\s*-->\s*\d+:\d+:\d+[,.]\d+")


def count_cues(path):
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    return len(TIME_RE.findall(text))


def added_date(path):
    """最初にコミットされた日（なければファイル更新日）。"""
    try:
        out = subprocess.run(
            ["git", "log", "--follow", "--diff-filter=A", "--format=%as", "--", str(path.relative_to(ROOT))],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.split()
        if out:
            return out[-1]
    except Exception:
        pass
    return datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()


def _http_get_json(url, timeout=15):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["curl", "-sS", "-m", str(timeout), url],
            capture_output=True, text=True, timeout=timeout + 5,
        )
        if out.returncode == 0 and out.stdout.strip().startswith("{"):
            return json.loads(out.stdout)
    except Exception:
        pass
    return None


def fetch_oembed(vid):
    url = "https://www.youtube.com/oembed?" + urllib.parse.urlencode(
        {"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"})
    for _ in range(2):
        d = _http_get_json(url, timeout=15)
        if d:
            return {"title": d.get("title") or None, "channel": d.get("author_name") or None}
        time.sleep(1)
    return None


def fetch_description(vid):
    try:
        out = subprocess.run(
            ["yt-dlp", "--skip-download", "--no-warnings", "--print", "description",
             f"https://www.youtube.com/watch?v={vid}"],
            capture_output=True, text=True, timeout=25)
        if out.returncode == 0:
            return out.stdout
    except Exception:
        pass
    return None


# ---------------- タグ推定 ----------------
HANGUL = r"가-힣"
KATAKANA = r"ァ-ヶー"
PARTICLES = [
    "이", "가", "은", "는", "을", "를", "의", "에", "와", "과",
    "도", "만", "랑", "이랑", "에게", "한테", "까지", "부터",
    "님", "씨", "야", "아", "랑은", "로는", "로",
]
_PARTS_RE = "|".join(sorted(map(re.escape, PARTICLES), key=len, reverse=True))


def _alias_regex(alias):
    """別名にマッチする正規表現。文字種に応じて語の境界を判定する。"""
    a = re.escape(alias)
    if re.search(f"[{HANGUL}]", alias):
        pre = f"(?<![{HANGUL}])"
        post = f"(?:(?![{HANGUL}])|(?=(?:{_PARTS_RE})+(?![{HANGUL}])))"
        return re.compile(pre + a + post)
    if re.search(f"[{KATAKANA}]", alias):
        return re.compile(f"(?<![{KATAKANA}])" + a + f"(?![{KATAKANA}])")
    return re.compile(r"(?<![A-Za-z0-9_])" + a + r"(?![A-Za-z0-9_])", re.IGNORECASE)


def find_tags(text, entries, ignore):
    """entries: [{name, aliases}]。text 中に別名が出てきた canonical name のリストを返す。"""
    for ph in ignore:
        text = text.replace(ph, " ")
    order = {e["name"]: idx for idx, e in enumerate(entries)}
    cands = []
    for e in entries:
        for al in e.get("aliases", []):
            cands.append((len(al), al, e["name"]))
    cands.sort(key=lambda x: -x[0])
    masked = text
    matched = set()
    for _, al, name in cands:
        rx = _alias_regex(al)
        if rx.search(masked):
            matched.add(name)
            masked = rx.sub(lambda m: " " * len(m.group(0)), masked)
    return sorted(matched, key=lambda n: order.get(n, 9999))


def clean_description(desc):
    """ハッシュタグだけの行（チャンネル定型の全員一覧など）を除く。"""
    keep = []
    for line in (desc or "").splitlines():
        toks = line.split()
        if toks and sum(1 for t in toks if t.startswith("#")) >= max(1, len(toks) * 0.8):
            continue
        keep.append(line)
    return "\n".join(keep)


def _canonical_map(entries):
    """手動上書き用: 正規名・別名(ko/ja/aliases) -> 正規名のマップ。"""
    mp = {}
    for e in entries:
        name = e["name"]
        mp[name] = name
        mp[name.lower()] = name
        for key in ("ko", "ja"):
            if e.get(key):
                mp[e[key]] = name
                mp[e[key].lower()] = name
        for al in e.get("aliases", []):
            mp[al] = name
            mp[al.lower()] = name
    return mp


def _normalize_list(items, cmap):
    out = []
    for x in items:
        s = str(x).strip()
        if not s:
            continue
        norm = cmap.get(s) or cmap.get(s.lower()) or s
        if norm not in out:
            out.append(norm)
    return out


def derive_tags(vid, title, channel, desc, td, override):
    groups_def = td.get("groups", [])
    members_def = td.get("members", [])
    ignore = td.get("ignore_phrases", [])
    g_order = {g["name"]: idx for idx, g in enumerate(groups_def)}
    g_map = _canonical_map(groups_def)
    m_map = _canonical_map(members_def)

    text = (title or "") + "\n" + (channel or "")
    if desc and channel not in td.get("description_channels_excluded", []):
        text += "\n" + clean_description(desc)

    groups = find_tags(text, groups_def, ignore)
    cg = td.get("channel_group", {}).get(channel or "")
    if cg and cg not in groups:
        groups.append(cg)

    members = find_tags(text, members_def, ignore)
    mgroup = {m["name"]: m.get("group") for m in members_def}
    for m in members:
        g = mgroup.get(m)
        if g and g not in groups:
            groups.append(g)
    groups.sort(key=lambda n: g_order.get(n, 9999))

    ov = override.get(vid) or {}
    if "group" in ov:
        groups = _normalize_list(ov["group"], g_map)
    if "members" in ov:
        members = _normalize_list(ov["members"], m_map)
    ch = channel or ""
    if "channel" in ov:
        ch = str(ov["channel"] or "").strip()
    return groups, ch, members


def share_page(vid, title, cues):
    t = html.escape(title, quote=True)
    sn = html.escape(SITE_NAME, quote=True)
    desc = html.escape(f"日本語字幕つきで観られます（{cues}行）。インストール不要。", quote=True)
    watch_rel = f"../../{WATCH_PATH}?v={vid}"
    watch_abs = f"{BASE_URL}/{WATCH_PATH}?v={vid}"
    og_url = f"{BASE_URL}/v/{vid}/"
    img = html.escape(OG_IMAGE_TEMPLATE.format(id=vid), quote=True)
    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{t} | {sn}</title>
<meta name="robots" content="noindex">
<meta property="og:type" content="video.other">
<meta property="og:site_name" content="{sn}">
<meta property="og:title" content="{t}">
<meta property="og:description" content="{desc}">
<meta property="og:image" content="{img}">
<meta property="og:url" content="{og_url}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{t}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{img}">
<meta http-equiv="refresh" content="0;url={watch_rel}">
<link rel="canonical" href="{watch_abs}">
</head><body><p><a href="{watch_rel}">日本語字幕つきで観る</a></p>
<script>var p=new URLSearchParams(location.search),t=p.get("t");location.replace("{watch_rel}"+(t?"&t="+encodeURIComponent(t):"")+location.hash);</script></body></html>
"""


def sync_static_og(path, og_url):
    """index.html / watch.html の og:url と og:site_name を site_config.json に同期する。"""
    if not path.exists() or not BASE_URL:
        return
    src = path.read_text(encoding="utf-8")
    dst = re.sub(
        r'(<meta\s+property="og:url"\s+content=")[^"]*(")',
        rf"\g<1>{html.escape(og_url, quote=True)}\g<2>",
        src,
        count=1,
    )
    dst = re.sub(
        r'(<meta\s+property="og:site_name"\s+content=")[^"]*(")',
        rf"\g<1>{html.escape(SITE_NAME, quote=True)}\g<2>",
        dst,
        count=1,
    )
    if dst != src:
        path.write_text(dst, encoding="utf-8")


def _clean_watch_path():
    return WATCH_PATH[:-5] if WATCH_PATH.endswith(".html") else WATCH_PATH


def print_x_share_links(target_videos):
    if not target_videos or not BASE_URL:
        return
    watch_clean = _clean_watch_path()
    print(f"\n=== X投稿用リンク ({len(target_videos)}件) ===")
    for v in target_videos:
        vid = v["id"]
        title = v["title"]
        og_url = f"{BASE_URL}/v/{vid}/"
        watch_url = f"{BASE_URL}/{watch_clean}?v={vid}"
        post_text = f"{title}\n日本語字幕つき" if title and title != vid else "日本語字幕つき動画"
        tags = []
        for name in (v.get("group") or []) + (v.get("members") or []):
            tag = re.sub(r"\W", "", str(name))
            if tag and tag not in tags:
                tags.append(tag)
        if tags:
            post_text += "\n" + " ".join(f"#{tag}" for tag in tags)
        intent_url = "https://x.com/intent/post?" + urllib.parse.urlencode(
            {"text": post_text, "url": og_url}
        )
        print(f"[{vid}] {title}")
        print(f"  X共有URL (OGP): {og_url}")
        print(f"  視聴URL:        {watch_url}")
        print(f"  X投稿リンク:    {intent_url}")


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="subtitles/*/audio_ja.srt から index.json と共有ページ v/<id>/ を生成し、新規・指定動画のX投稿用リンクを出力する。"
    )
    p.add_argument("--offline", action="store_true", help="ネットワークアクセスせずキャッシュのみ使う")
    p.add_argument("--refresh-meta", action="store_true", help="チャンネル名・概要欄を全件取り直す")
    p.add_argument(
        "--share",
        action="append",
        default=[],
        metavar="VIDEO_ID",
        help="X投稿用リンクを出力する動画ID（複数回指定・カンマ区切り可）",
    )
    p.add_argument(
        "video_ids",
        nargs="*",
        metavar="VIDEO_ID",
        help="X投稿用リンクを出力する動画ID（位置引数でも指定可）",
    )
    return p.parse_args(argv)


def main():
    args = parse_args(sys.argv[1:])
    offline = args.offline
    refresh = args.refresh_meta
    old = {}
    if INDEX.exists():
        try:
            for v in json.loads(INDEX.read_text(encoding="utf-8")).get("videos", []):
                old[v["id"]] = v
        except Exception:
            pass
    cache = load_json(META_CACHE, {})
    td = load_json(TAGS_DICT, {})
    override = {k: v for k, v in load_json(OVERRIDE, {}).items() if not k.startswith("_")}

    videos = []
    active_ids = set()
    new_cache = {}
    for d in sorted(SUBS.iterdir()):
        srt = d / "audio_ja.srt"
        if not (d.is_dir() and ID_RE.match(d.name) and srt.exists()):
            continue
        vid = d.name
        active_ids.add(vid)
        prev = old.get(vid, {})
        meta = dict(cache.get(vid, {}))
        title = prev.get("title")
        if (not title or title == vid or not meta.get("channel") or refresh) and not offline:
            oe = fetch_oembed(vid)
            if oe:
                if not title or title == vid or refresh:
                    title = oe.get("title") or title
                if oe.get("channel"):
                    meta["channel"] = oe["channel"]
        title = title or vid
        if ("description" not in meta or refresh) and not offline:
            desc = fetch_description(vid)
            if desc is not None:
                meta["description"] = desc
        new_cache[vid] = meta

        groups, channel, members = derive_tags(
            vid,
            title,
            meta.get("channel") or prev.get("channel"),
            meta.get("description"),
            td,
            override,
        )
        videos.append({
            "id": vid,
            "title": title,
            "added": prev.get("added") or added_date(srt),
            "cues": count_cues(srt),
            "group": groups,
            "channel": channel,
            "members": members,
        })
        if title == vid:
            print(f"warn: タイトル取得できず（IDのまま）: {vid}", file=sys.stderr)

    videos.sort(key=lambda v: (v["added"], v["id"]), reverse=True)
    INDEX.write_text(
        json.dumps(
            {"updated": date.today().isoformat(), "site_name": SITE_NAME, "videos": videos},
            ensure_ascii=False,
            indent=1,
        ) + "\n",
        encoding="utf-8",
    )
    META_CACHE.write_text(
        json.dumps(new_cache, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    SHARE.mkdir(parents=True, exist_ok=True)
    for v in videos:
        p = SHARE / v["id"] / "index.html"
        p.parent.mkdir(parents=True, exist_ok=True)
        content = share_page(v["id"], v["title"], v["cues"])
        if not p.exists() or p.read_text(encoding="utf-8") != content:
            p.write_text(content, encoding="utf-8")

    for existing_dir in list(SHARE.iterdir()):
        if existing_dir.is_dir() and existing_dir.name not in active_ids:
            shutil.rmtree(existing_dir)

    sync_static_og(ROOT / "index.html", f"{BASE_URL}/")
    sync_static_og(ROOT / "watch.html", f"{BASE_URL}/{WATCH_PATH}")
    sync_static_og(ROOT / "extension.html", f"{BASE_URL}/extension.html")

    print(f"{len(videos)} videos -> {INDEX.relative_to(ROOT)}")

    by_id = {v["id"]: v for v in videos}
    share_ids = []
    seen = set()
    for v in videos:
        if v["id"] not in old and v["id"] not in seen:
            share_ids.append(v["id"])
            seen.add(v["id"])
    raw_req = []
    for item in list(args.share) + list(args.video_ids):
        for tok in item.split(","):
            tok = tok.strip()
            if tok:
                raw_req.append(tok)
    for vid in raw_req:
        if vid not in by_id:
            print(f"warn: 指定された動画IDが見つかりません: {vid}", file=sys.stderr)
            continue
        if vid not in seen:
            share_ids.append(vid)
            seen.add(vid)
    if share_ids:
        print_x_share_links([by_id[vid] for vid in share_ids])


if __name__ == "__main__":
    main()

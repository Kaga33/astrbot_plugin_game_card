"""维护者只读复核工具。python -m tools.check_nte_guide 妮夏"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date, datetime
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from core.games.nte import cn_guide, everness
from core.games.nte.adapter import NteAdapter
from core.games.nte.domestic import CN_TIME, _NOTICE, historical_release, released_characters
from core.games.nte.profile import NteProfiles
from core.games.nte.sources import http_get_text, load_i18n_terms
from core.games.nte.station import STATION, parse_station_profile
from core.paths import RuntimePaths


def article_digest(page: str, *, name: str, article: dict, opened: datetime, checked: date) -> str:
    """只取原帖的结构化正文。相关推荐、评论和脚本其他部分不能作为证据。"""
    records = [
        body for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", page, re.S | re.I)
        if re.search(r'\bdata-hid=["\x27]moment-ld-json["\x27]', attrs)
        and re.search(r'\btype=["\x27]application/ld\+json["\x27]', attrs)
    ]
    if len(records) != 1:
        raise ValueError("原帖结构化数据缺失或重复")
    post = json.loads(records[0])
    author = post["author"]
    text = post["text"]
    if (post["@type"] != "DiscussionForumPosting"
            or post["url"] != "https://www.taptap.cn/moment/" + article["id"]
            or author["url"] != "https://www.taptap.cn/user/" + article["user"]
            or author["name"] != article["author"] or name not in post["headline"]
            or "异环" not in post["headline"] or name not in text):
        raise ValueError("原帖作者、网址或角色不符")
    created = datetime.fromisoformat(post["datePublished"])
    modified = datetime.fromisoformat(post["dateModified"])
    if (not created.tzinfo or not modified.tzinfo or not opened <= created <= modified
            or modified.astimezone(CN_TIME).date() > checked):
        raise ValueError("原帖发布早于开放或复核后又有改动")
    normalized = re.sub(r"[\s\u200b]+", "", text)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def check(name: str) -> None:
    raw = cn_guide._bundled(name)
    if not raw:
        raise ValueError("未找到同名内置攻略")
    plan = json.loads(raw)
    notice = plan["notice"]
    if name != plan["name"] or not _NOTICE.fullmatch(notice):
        raise ValueError("无效的角色或官网公告")
    page = http_get_text(notice, max_bytes=2_000_000)
    now = datetime.now(CN_TIME)
    releases = released_characters(page, notice, now)
    rows = [r for r in releases if r["name"] == name]
    if len(rows) != 1:
        raise ValueError("没有唯一且已开放的同名棋盘")
    opened = datetime.fromisoformat(rows[0]["start"])
    historical = historical_release(name, now)
    if historical and (historical["notice"] != notice or historical["grade"] != rows[0]["grade"]
                       or datetime.fromisoformat(historical["start"]) != opened):
        raise ValueError("历史实装记录与官网公告不符，请复核公告、等级与开放时间")
    entry = {"name": name, "cn_notice": notice, "rarity_grade": rows[0]["grade"]}
    # 维护者复核只用本次公开响应，不写入插件运行目录或复用其旧缓存。
    with TemporaryDirectory() as tmp:
        cache_dir = Path(tmp)
        entries = NteAdapter().probe_catalog_for_runtime(runtime_paths=RuntimePaths.from_data_dir(tmp))
        catalog = {e.name: e.raw for e in entries}
        if name not in catalog:
            raise ValueError("阶段一目录尚未确认该角色")
        station = http_get_text(f"{STATION}/{quote(name, safe='')}", max_bytes=4_000_000)
        profile = parse_station_profile(station, name)
        everness.enrich_station_profile(profile, load_i18n_terms(), http_get_text, cache_dir=cache_dir, proxy=None)
        if not profile.get("everness_id") or profile["everness_id"] != plan["everness_id"]:
            raise ValueError("Everness 无法核实角色 ID")
        profiles = NteProfiles(cache_dir, http_get_text)
        profiles.load_roster()
        for teammate, icon in profiles.teammate_icons().items():
            catalog[teammate] = {**catalog.get(teammate, {}), "team_icon": icon}
    cn_guide._validate(plan, entry, profile, catalog)
    print(f"[OK] {name} 的开放公告、档案、图鉴 ID、测算结构和编队成员匹配")
    checked = date.fromisoformat(plan["checked"])
    for article in plan["articles"]:
        url = "https://www.taptap.cn/moment/" + article["id"]
        page = http_get_text(url, max_bytes=4_000_000)
        digest = article_digest(page, name=name, article=article, opened=opened, checked=checked)
        if digest != article["text_sha256"]:
            raise ValueError(f"{article['author']} 的正文已变化，须重新阅读 {url}。当前正文摘要为 {digest}")
        print(f"[OK] {article['author']} · {article['usage']}")
    print("原帖核对完成。请另行复看弧盘对比表，并用同一队伍复算逐项觉醒。")


def main():
    parser = argparse.ArgumentParser(description="只读核对异环国服攻略与公开原帖")
    parser.add_argument("name", help="角色中文全名")
    args = parser.parse_args()
    try:
        check(args.name)
    except (OSError, HTTPException, ValueError, TypeError, AttributeError, KeyError, RuntimeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()

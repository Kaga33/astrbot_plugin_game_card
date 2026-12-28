"""异环信息站中文档案。仅为已通过目录门控的角色补资料，页面本身不能证明国服开放。"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from html import unescape
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote

from ...aliases import safe_filename
from ...dict_cache import is_retryable_http_error, load_cached_dict, save_cached_dict
from ...material_steps import NTE_SKILLS, attach_steps
from ...quality import detect_english_leak, has_cjk

STATION = "https://www.ntestation.com"
_SLOTS = {"普通攻击": "Basic Attack", "变轨技能": "Redirect Skill", "极轨终结": "Ultimate", "援护技": "Support Skill"}
_IMAGE = re.compile(r'href="(/images/[a-f0-9]/[a-f0-9]{2}/([A-Za-z0-9_-]+)\.png)"')
_COSTS = {
    "ascension": ("等级", "突破等级", "甲硬币", "异象掉落材料", "角色突破材料"),
    "skill_upgrade": ("等级", "突破等级", "甲硬币", "异能升级材料", "异象掉落材料", "周本材料"),
}


def _plain(raw: str) -> str:
    text = unescape(re.sub(r"<[^>]*>", "", raw))
    return re.sub(r"\s+", " ", text).strip().replace("（对boss不生效）", "（对首领不生效）")


def _zh(text: str) -> bool:
    return has_cjk(text) and not detect_english_leak(text) and not re.search(r"[<>{}]|\$undefined|待补充", text)


def _rows(table: str) -> list[list[str]]:
    return [re.findall(r"<td\b[^>]*>(.*?)</td>", tr, re.S)
            for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S) if "<td" in tr]


def _pairs(table: str) -> list[tuple[str, str]]:
    return [(_plain(row[0]), _plain(row[1])) for row in _rows(table) if len(row) == 2]


def _totals(table: str, kind: str, steps: dict) -> list[dict]:
    """按确切表头和完整阶段计数。常规技能表按一项列出，不能把被动、周本列混算。"""
    columns = _COSTS[kind]
    if tuple(map(_plain, re.findall(r"<th\b[^>]*>(.*?)</th>", table, re.S))) != columns:
        return []
    skill = kind == "skill_upgrade"
    levels = range(1, 10) if skill else range(20, 80, 10)
    rows = _rows(table)
    if len(rows) != len(levels):
        return []
    items: dict[str, dict] = {}
    coins = 0
    per_level = []
    for level, cells in zip(levels, rows):
        if len(cells) != len(columns) or _plain(cells[0]) != str(level):
            return []
        if not skill and _plain(cells[1]) != str(level // 10 - 1):
            return []
        cost = _plain(cells[2])
        if not re.fullmatch(r"[1-9]\d{0,7}", cost):
            return []
        coins += int(cost)
        row = {"甲硬币": int(cost)}
        for col, raw in enumerate(cells[3:], start=3):
            text = _plain(raw)
            if text == "无" and col == len(cells) - 1 and (level <= 5 if skill else level == 20):
                continue
            match = re.fullmatch(r"([^*×]{1,32}?)\s*[*×]\s*([1-9]\d{0,3})", text)
            if not match or not _zh(match[1]):
                return []
            name = match[1]
            image = _IMAGE.search(raw)
            url = STATION + image[1] if image else ""
            item = items.setdefault(name, {"name": name, "count": 0, "icon_url": url, "rarity": 0})
            if item["icon_url"] != url:
                return []
            item["count"] += int(match[2]) * (4 if skill else 1)
            row[name] = row.get(name, 0) + int(match[2])
        per_level.append(row)
    # 原表对应一项常规技能。保留单项明细，整组仍按四项计。
    slots = NTE_SKILLS.values() if skill else ("突破",)
    steps[kind] = {slot: per_level for slot in slots}
    return [*items.values(), {
        "name": "甲硬币", "count": coins * (4 if skill else 1), "rarity": 3,
        "icon_url": STATION + "/images/b/b2/Item_Coin_Beetle.png",
    }]


def _nodes(section: str, name: str, *, resonance: bool) -> list[dict]:
    pattern = r"([36])次觉醒后额外获得[：:]\s*(.+)" if resonance else r"觉醒([1-6])[：:]\s*(.+)"
    nodes = {}
    for key, summary in _pairs(section):
        if name == "Exe" and key == "觉醒2：define X/Y":
            key = "觉醒2：定义 X/Y"
        match = re.fullmatch(pattern, key)
        if not match or not _zh(match[2]) or not _zh(summary):
            continue
        n = int(match[1])
        if n in nodes:
            return []
        nodes[n] = {"node": f"{n}觉共鸣" if resonance else f"{n}觉", "node_num": n,
                    "title": match[2], "summary": summary}
    return [nodes[n] for n in sorted(nodes)]


def parse_station_profile(page: str, name: str) -> dict:
    if (not name or f"<title>{name} - 异环信息站</title>" not in page
            or f'"wgPageName":"{name}"' not in page):
        return {}
    # 提示浮层可在属性值中嵌套 HTML，先剔除整个属性，只保留正文中可见的术语。
    body = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1>", "", page)
    body = re.sub(r'\sdata-simple-tooltip="[^"]*"', "", body)
    info = re.search(r'<table class="ci-infotemp-table"[^>]*>(.*?)</table>', body, re.S)
    if not info:
        return {}
    fields = dict(_pairs(info[1]))
    names = fields.get("姓名", "")
    if not names.startswith(name + "（中）"):
        return {}
    en = re.search(r"([a-zA-Z][a-zA-Z .'-]{0,40})（英）", names)
    version = re.match(r"\d+\.\d+", fields.get("实装版本", ""))
    role = re.split("[：:、]", fields.get("战斗定位", ""))
    group = [fields.get(k, "") for k in ("所属", "异能")]
    steps = {}
    profile = {
        "name": name, "station": True, "en_name": en[1] if en else "",
        "version": version[0] if version else "",
        "title": " · ".join(t for t in group if _zh(t) and t != "无"),
        "element": fields.get("属性", ""), "arc_compat": fields.get("弧盘适配", ""),
        "tags": [tag.strip() for tag in role if _zh(tag)],
        "skills": {}, "passives": [], "materials": {},
    }
    if not _zh(profile["element"]) or not _zh(profile["arc_compat"]) or not profile["tags"]:
        return {}
    grade = re.search(rf"{re.escape(name)}是游戏中的([SA])级可操作角色", _plain(body))
    if grade:
        profile["rarity_grade"] = grade[1]
    # 只取同一角色信息框的原图和同名头像。觉醒原画含人物，不能用作背景。
    header = body[:info.start()].rsplit('class="ci-img-item" data-ci-index="0"', 1)[-1]
    portraits = {(path, stem) for path, stem in _IMAGE.findall(header) if stem.endswith("_Normal")}
    if len(portraits) == 1:
        path, stem = portraits.pop()
        profile["portrait"] = STATION + path
        token = stem.removesuffix("_Normal")
        icon = token + "_Icon.png"
        digest = hashlib.md5(icon.encode()).hexdigest()
        profile["avatar"] = f"{STATION}/images/{digest[0]}/{digest[:2]}/{icon}"

    parts = re.split(r"<h[123]\b[^>]*>(.*?)</h[123]>", body, flags=re.S)
    for header, section in zip(parts[1::2], parts[2::2]):
        heading = _plain(header)
        slot, _, title = heading.partition("：")
        if heading == "角色介绍":
            paragraph = re.search(r"<p>(.*?)</p>", section, re.S)
            if paragraph and _zh(_plain(paragraph[1])):
                profile["description"] = _plain(paragraph[1])
        elif slot in _SLOTS and _zh(title):
            pairs = _pairs(section)
            if pairs and pairs[0][0] in (heading, title):
                summary = pairs[0][1]
                if name == "Exe" and title == "失配拓扑":
                    summary = summary.replace("return NULL;", "返回空值。")
                if _zh(summary):
                    profile["skills"][_SLOTS[slot]] = {"name": title, "summary": summary}
        elif heading == "被动技能":
            profile["passives"].extend({"name": k, "summary": v} for k, v in _pairs(section)
                                       if _zh(k) and _zh(v))
        elif heading == "空幕特性":
            # 只取本角色的短句，不把后续形状示意、攻略或其他等级的词条当作驱动特化。
            paragraph = re.search(r"<p>(.*?)</p>", section, re.S)
            effect = _plain(paragraph[1]) if paragraph else ""
            drive = re.fullmatch(r"每装配一个([ⅠⅡⅢⅣ])型驱动，使[\u4e00-\u9fff]{2,12}\d+(?:\.\d+)?%[。]?", effect)
            if drive:
                profile["console_spec"] = {"title": f"{drive[1]}型驱动特化", "effect": effect}
        elif heading in ("觉醒效果", "共鸣效果"):
            resonance = heading == "共鸣效果"
            profile["resonances" if resonance else "awakenings"] = _nodes(section, name, resonance=resonance)
        elif heading in ("角色突破材料", "常规技能"):
            kind = "ascension" if heading == "角色突破材料" else "skill_upgrade"
            profile["materials"][kind] = _totals(section, kind, steps)
    mats = profile["materials"]
    if mats.get("ascension"):
        mats["ascension_note"] = "1 至 6 阶突破合计，不含角色升级消耗"
    if len(profile["skills"]) != 4:
        mats.pop("skill_upgrade", None)
    if mats.get("skill_upgrade"):
        mats["skill_upgrade_note"] = "四项常规技能各从 1 级升至 10 级，不含被动"
    attach_steps("nte", mats, steps)
    return profile if profile["skills"] or profile.get("awakenings") else {}


def fetch_station_profile(name: str, get_text: Callable, *, proxy: str | None, cache_dir: Path) -> dict:
    cache = cache_dir / "station" / f"{safe_filename(name)}.json"
    profile = {}
    for attempt in range(2):
        try:
            page = get_text(f"{STATION}/{quote(name, safe='')}", proxy=proxy, timeout=9)
            profile = parse_station_profile(page, name)
        except (OSError, HTTPException, ValueError) as exc:
            if not attempt and is_retryable_http_error(exc):
                time.sleep(1)
                continue
            break
        if profile:
            if (len(profile["skills"]) == 4 and len(profile.get("awakenings", [])) == 6
                    and len(profile.get("resonances", [])) == 2
                    and all(profile["materials"].get(key) for key in _COSTS)):
                try:
                    save_cached_dict(cache, profile)
                except OSError as exc:
                    print(f"[WARN] {name} 的异环信息站档案缓存写入失败 ({exc})")
                return profile
            break
        break
    cached = load_cached_dict(cache) or {}
    if cached.get("station") and cached.get("name") == name:
        return cached
    return profile

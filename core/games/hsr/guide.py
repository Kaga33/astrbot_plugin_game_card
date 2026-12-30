"""星铁攻略。优先采用同一角色的 Prydwen 推荐表，缺失的整组可从国服详情补充。"""

from __future__ import annotations

import re
from html import unescape
from pathlib import Path
from typing import Iterator

from ...aliases import normalize_key
from ...models import CatalogEntry
from ...quality import character_slot, detect_english_leak, has_cjk
from ..hoyo_api import yatta_items
from ..hoyo_profile import SR_ASSETS, components, valid_wiki, wiki_url
from ..zzz.sources import clean_html_text
from .guide_prydwen import _PATHS, _SLOTS, prydwen

_FIELDS = {
    "priority": "技能优先级", "weapons": "光锥", "sets": "遗器",
    "main_stats": "主词条", "sub_stats": "副词条", "teams": "配队",
}


def _rows(page: dict) -> Iterator[tuple[str, list[str]]]:
    for label in ("光锥推荐", "遗器推荐", "配队推荐"):
        for data in components(page, "character_rich", label):
            html = data.get("richText")
            if not isinstance(html, str):
                continue
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", html, re.S):
                yield label, re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)


def _linked_entries(cell: str) -> Iterator[dict]:
    for tag in re.findall(r"<span\b[^>]+>", cell):
        attrs = dict(re.findall(r'data-entry-(\w+)="([^"]*)"', tag))
        if attrs.get("type") == "entry" and attrs.get("id", "").isdigit() and attrs.get("title"):
            yield {k: unescape(v) for k, v in attrs.items()}


def _icon(url: str) -> str:
    return url if re.fullmatch(r"https://(?:act-upload|uploadstatic)\.mihoyo\.com/sr-wiki/[\w./-]+", url) else ""


def _chinese(text: str) -> bool:
    return (has_cjk(text) and len(text) <= 48 and not detect_english_leak(text)
            and not re.search(r"[\u3040-\u30ff<>$]", text))


def _zh_cone(cells: list[str], equipment: dict, path: str | None) -> dict:
    # 只认光锥行自己的跳转与图标。下方“推荐度”星数与光锥稀有度无关。
    links = re.findall(r'<a\b[^>]*href="(?:https://bbs\.mihoyo\.com)?/sr/wiki/content/\d+/detail[^"]*"[^>]*>'
                       r'(.*?)</a>', cells[1], re.S)
    images = re.findall(r'<img\b[^>]*src="([^"]+)"', cells[0])
    if len(links) != 1 or len(images) != 1 or not _chinese(name := clean_html_text(links[0])):
        return {}
    data = {"name": name, "icon_url": _icon(images[0])}
    matches = [row for row in equipment.values() if row.get("name") == name]
    if len(matches) == 1:
        row = matches[0]
        paths = _PATHS.get((row.get("types") or {}).get("pathType"))
        if paths and path and paths[0] != path:
            return {}
        if row.get("rank") in (3, 4, 5):
            data["rarity"] = row["rank"]
    return data


def _zh_team(cells: list[str], entry: CatalogEntry, by_id: dict[str, CatalogEntry]) -> dict:
    names = []
    for cell in cells:
        links = list(_linked_entries(cell))
        if len(links) != 1:
            return {}
        role = by_id.get(links[0]["id"])
        if (not role or normalize_key(links[0]["title"]) !=
                normalize_key(re.sub(r"（[男女]）$", "", role.name))):
            return {}
        names.append(role.name if role.name == entry.name else re.sub(r"（[男女]）$", "", role.name))
    if entry.name not in names or len({character_slot("hsr", n) for n in names}) != 4:
        return {}
    return {"members": [{"name": n} for n in names], "tag": "米游社推荐"}


def _domestic(entry: CatalogEntry, catalog: list[CatalogEntry], page: dict, equipment: dict) -> dict:
    if not entry.entry_id.isdigit() or not valid_wiki("hsr", entry, page):
        return {}
    by_id = {e.entry_id: e for e in catalog if e.is_preview is False}
    guide = {k: [] for k in _FIELDS}
    for label, cells in _rows(page):
        if label == "光锥推荐" and len(cells) == 2:
            item = _zh_cone(cells, equipment, entry.raw.get("path"))
            if item and all(w["name"] != item["name"] for w in guide["weapons"]):
                guide["weapons"].append(item)
        if label == "配队推荐" and len(cells) == 4:
            team = _zh_team(cells, entry, by_id)
            if team and team not in guide["teams"]:
                guide["teams"].append(team)
        if label != "遗器推荐" or len(cells) != 2:
            continue
        kind = clean_html_text(cells[0]).strip("※ ")
        text = clean_html_text(cells[1]).replace(">", "＞")
        if kind in ("隧洞遗器", "位面饰品"):
            for link in _linked_entries(cells[1]):
                title = link["title"]
                if not _chinese(title) or any(s["name"] == title for s in guide["sets"]):
                    continue
                item = {"kind": kind, "name": title, "icon_url": _icon(link.get("icon", ""))}
                if kind == "位面饰品":
                    item["pieces"] = 2
                elif re.search(re.escape(title) + r"\s*(?:四|4)件套", text):
                    item["pieces"] = 4
                guide["sets"].append(item)
        elif kind == "主词条" and not guide["main_stats"]:
            for slot, value in re.findall(r"【(躯干|脚部|位面球|连结绳)】([^【\n]+)", text):
                if _chinese(value):
                    guide["main_stats"].append({"slot": slot, "stat": value.strip()})
        elif kind == "副词条" and not guide["sub_stats"] and _chinese(text):
            guide["sub_stats"] = [text]
    return guide


def _backup_icons(guide: dict, sections: dict) -> None:
    """光锥图用光锥编号，遗器图用词典的套装图编号。按同一件装备补图，不能改变推荐。"""
    for key, section in (("weapons", "equipment"), ("sets", "relic")):
        for item in guide.get(key, []):
            matches = [row for row in sections[section].values() if row.get("name") == item["name"]]
            if len(matches) != 1:
                continue
            row = matches[0]
            icon = str(row.get("icon") or "")
            if section == "equipment":
                if not re.fullmatch(r"\d{5}", icon) or icon != str(row.get("id")):
                    continue
            elif (not re.fullmatch(r"71\d{3}", icon)
                  or row.get("isPlanarSuit") is not (item["kind"] == "位面饰品")):
                continue
            key_url = "icon_fallback_url" if item.get("icon_url") else "icon_url"
            item[key_url] = f"{SR_ASSETS}{section}/{icon}.png"


def _complete_stats(rows: list[dict]) -> bool:
    return (len(rows) == len(_SLOTS)
            and {r.get("slot") for r in rows if r.get("stat")} == set(_SLOTS.values()))


def _compatible_stats(primary: list[dict], backup: list[dict]) -> bool:
    """只能使用完整的同一张国服词条表，已有槽位的选项和优先级均须吻合。"""
    if not _complete_stats(backup):
        return False

    def normalized(value):
        return re.sub(r"\s+", "", value).replace("＞", ">").replace(">=", "≥").replace("／", "/")

    stats = {r["slot"]: normalized(r["stat"]) for r in backup}
    return all(stats.get(r["slot"]) == normalized(r["stat"]) for r in primary)


def fetch_guide(entry: CatalogEntry, catalog: list[CatalogEntry], *, cache_dir: Path,
                proxy: str | None = None, page: dict | None = None) -> dict:
    """只读取已开放目标。Yatta 各词典独立回退，缺译名时仍可用米游社的简中原文。"""
    if entry.is_preview is not False or not any(
        c.entry_id == entry.entry_id and c.name == entry.name and c.is_preview is False
        and c.raw.get("avatar_id") == entry.raw.get("avatar_id") for c in catalog
    ):
        return {}
    sections = {}
    for section in ("avatar", "equipment", "relic"):
        try:
            sections[section] = yatta_items("hsr", section, cache_dir=cache_dir, proxy=proxy)
        except Exception as exc:
            print(f"[WARN] 星铁 {section} 词典不可用：{exc}")
            sections[section] = {}
    try:
        guide = prydwen(entry, catalog, sections["avatar"], sections["equipment"], sections["relic"], proxy)
    except Exception as exc:
        print(f"[WARN] {entry.name} 的 Prydwen 攻略不可用：{exc}")
        guide = {}
    primary = guide.get("main_stats") or []
    additions = []
    if page and (not all(guide.get(key) for key in _FIELDS) or not _complete_stats(primary)):
        try:
            cn = _domestic(entry, catalog, page, sections["equipment"])
        except (KeyError, AttributeError, TypeError, ValueError):
            print(f"[WARN] {entry.name} 的米游社攻略格式异常")
            cn = {}
        for key, title in _FIELDS.items():
            if not cn.get(key):
                continue
            if not guide.get(key) or (key == "main_stats" and not _complete_stats(primary)
                                      and _compatible_stats(primary, cn[key])):
                guide[key] = cn[key]
                additions.append(title)
    used = [title for key, title in _FIELDS.items() if guide.get(key) and title not in additions]
    fields = (["定位"] if guide.get("role") else []) + used
    sources = [{"name": "Prydwen", "url": guide["url"], "fields": fields}] if fields else []
    if additions:
        sources.append({"name": "米游社", "url": wiki_url("hsr", entry.entry_id), "fields": additions})
    if not sources:
        return {}
    _backup_icons(guide, sections)
    guide.update(source="、".join(s["name"] for s in sources), url=sources[0]["url"], sources=sources)
    for source in sources:
        if "配队" in source["fields"]:
            guide.update(team_source=source["name"], team_url=source["url"])
    return guide

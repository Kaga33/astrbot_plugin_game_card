"""国服先行角色的公开图鉴补充。目录只供已实装角色匹配，不能用于判定开放。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from http.client import HTTPException
from http.cookiejar import CookieJar
from pathlib import Path

from ...aliases import safe_filename
from ...dict_cache import load_cached_dict, save_cached_dict
from .station import _SLOTS as STATION_SLOTS

SITE = "https://everness.info"
ASSETS = "https://api.everness.info/data/assets/"
_LIST = "query GetEspers($filter: EspersFilterInput) { espers(filter: $filter) { id name } }"
_DETAIL = """query GetEsperById($id: String!) {
  esper(id: $id) {
    id name rarity element_name hp atk def stats { id_stats values }
    abilities { id type type_name name icon }
    awaken { name icon }
  }
}"""
_SLOTS = {"melee": "Basic Attack", "skill": "Redirect Skill", "ultraskill": "Ultimate", "qte": "Support Skill"}
_LOCAL_SLOTS = {**STATION_SLOTS, "「援护技」": "Support Skill"}
_STATS = {
    "HPMaxBase": ("生命值", "hp"), "AtkBase": ("攻击力", "atk"), "DefBase": ("防御力", "def"),
    "CritBase": ("暴击率", ""), "CritDamageBase": ("暴击伤害", ""),
}


def _stats(esper: dict) -> dict:
    values = {}
    for stat in esper.get("stats") or []:
        if not isinstance(stat, dict):
            continue
        key, levels = stat.get("id_stats"), stat.get("values")
        if key not in _STATS or not isinstance(levels, list) or len(levels) != 80:
            continue
        label, check = _STATS[key]
        value = levels[-1]
        if (type(value) not in (int, float) or not 0 < value <= 1_000_000 or label in values
                or (check and esper.get(check) != value)):
            return {}
        values[label] = str(value) if check else f"{value}%"
    return {label: values[label] for label, _ in _STATS.values()} if len(values) == len(_STATS) else {}


def _match(esper: dict, profile: dict, cid: str, terms: dict) -> tuple[list[tuple[dict, str]], dict]:
    """按角色 ID、属性和中文名校对。槽位和标题均匹配才补图，共鸣不能借用觉醒素材。"""
    element = esper.get("element_name")
    element = terms.get("elements", {}).get(element, element)
    if (not re.fullmatch(r"[1-9][0-9]{2,7}", cid) or esper.get("id") != cid
            or esper.get("name") != profile.get("name")
            or not profile.get("element") or not profile.get("rarity_grade")
            or (profile.get("id") and profile["id"] != cid)
            or element != profile["element"]
            or {5: "S", 4: "A"}.get(esper.get("rarity")) != profile.get("rarity_grade")):
        return [], {}

    images = []
    skills, passives = profile["skills"], profile.get("passives") or []
    portrait = re.search(r"/([A-Za-z0-9_]+)_Normal\.png$", profile.get("portrait") or "")
    owner = portrait[1] if portrait else profile.get("en_name") or ""
    for row in esper.get("abilities") or []:
        if not isinstance(row, dict):
            continue
        kind, name, label = row.get("type"), row.get("name"), row.get("type_name")
        if not all(isinstance(v, str) and v for v in (kind, name, label)):
            continue
        if kind == "passive" and label in ("被动技能", "Passive Skill"):
            matches = [p for p in passives if p.get("name") == name]
            suffix = r"Pas[1-9]"
        elif kind in _SLOTS and _SLOTS[kind] == _LOCAL_SLOTS.get(label, label):
            matches = [skills.get(_SLOTS[kind]) or {}]
            suffix = kind
        else:
            continue
        if not name or len(matches) != 1 or matches[0].get("name") != name:
            continue
        icon = re.fullmatch(r"/Game/UI/(UI_Icon/Skill/([A-Za-z0-9_]+))", row.get("icon") or "")
        if not owner or not icon or not re.fullmatch(re.escape(owner) + "_" + suffix, icon[2], re.I):
            continue
        # 图鉴的 Passive_1 文件名为 Pas1。普通技能的大小写可与 ID 不同。
        stem = re.sub(r"_Passive_(\d+)$", r"_Pas\1", row.get("id") or "")
        if stem.casefold() == ("GA_" + icon[2]).casefold():
            images.append((matches[0], ASSETS + icon[1] + ".webp"))

    for node in profile.get("awakenings") or []:
        index = node["node_num"]
        if index not in range(1, 7):
            continue
        key = f"UI/player/YH_UI_juexingICON/{cid}_{index}"
        rows = [r for r in esper.get("awaken") or [] if isinstance(r, dict) and r.get("icon") == "/Game/UI/" + key]
        if len(rows) == 1 and rows[0].get("name") == node.get("title"):
            images.append((node, ASSETS + key + ".webp"))
    if len({id(t) for t, _ in images}) != len(images) or len({u for _, u in images}) != len(images):
        return [], {}
    return images, _stats(esper)


def enrich_station_profile(
    profile: dict, terms: dict, get_text: Callable, *, cache_dir: Path, proxy: str | None,
) -> None:
    """只补同一角色缺失的素材与满级裸面板。缓存中也只接受身份一致的完整快照。"""
    name = profile["name"]
    path = cache_dir / "everness" / f"{safe_filename(name)}.json"
    cached = load_cached_dict(path) or {}
    # 站点按公开页面的语言选择返回本地化内容。每次建独立的内存会话，不读浏览器、不落盘。
    language = CookieJar()
    ref = SITE + "/zh-Hans/espers"

    def fetch(query: str, variables: dict) -> dict:
        text = get_text(
            SITE + "/api/graphql", proxy=proxy, timeout=6, max_bytes=1_000_000,
            headers={"Content-Type": "application/json", "Referer": ref}, cookie_jar=language,
            body=json.dumps({"operationName": query.split("(")[0].split()[1],
                             "query": query, "variables": variables}).encode(),
        )
        result = json.loads(text)
        if result.get("errors"):
            raise ValueError("公开图鉴响应不完整")
        return result["data"]

    cid = ""
    best_images, best_stats = [], {}
    required = len(profile["skills"]) + len(profile.get("passives") or []) + len(profile.get("awakenings") or [])
    for online in (True, False):
        try:
            if online:
                get_text(ref, proxy=proxy, timeout=6, max_bytes=1_000_000, cookie_jar=language)
                rows = fetch(_LIST, {})["espers"]
                ids = [r.get("id") for r in rows if isinstance(r, dict) and r.get("name") == name]
                if not ids:
                    continue
                if len(ids) != 1 or not isinstance(ids[0], str) or not re.fullmatch(r"[1-9][0-9]{2,7}", ids[0]):
                    return
                cid = ids[0]
                esper = fetch(_DETAIL, {"id": cid})["esper"]
            else:
                esper = cached
                cid = cid or cached.get("id", "")
            images, stats = _match(esper, profile, cid, terms)
            if not (images or stats):
                continue
        except (OSError, HTTPException, AttributeError, KeyError, TypeError, ValueError, RecursionError):
            continue

        # 网络缺行时优先复用曾完整校验的同一 ID；未通过身份核验的记录不能互补。
        complete = (len(images) == required and len(profile["skills"]) == 4
                    and len(profile.get("awakenings") or []) == 6 and stats)
        if not online and not complete:
            continue
        best_images, best_stats = images, stats
        if online and complete:
            try:
                save_cached_dict(path, esper)
            except OSError as exc:
                print(f"[WARN] {name} 的 Everness 图鉴缓存写入失败 ({exc})")
            break
    for target, url in best_images:
        if not target.get("icon_url"):
            target["icon_url"] = url
    if best_stats and not profile.get("base_stats"):
        profile["base_stats"] = best_stats
    if best_images or best_stats:
        profile["everness_id"] = cid

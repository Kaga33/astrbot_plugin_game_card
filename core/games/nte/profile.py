"""NTE DB 公开简中资料。角色、技能与消耗都按源 ID 关联，绝不使用日文 fallback。"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from html import unescape
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ...dict_cache import is_retryable_http_error, load_cached_dict, save_cached_dict
from ...material_steps import NTE_SKILLS, attach_steps, counts
from ...quality import detect_english_leak, has_cjk
from .scaling import RULES, ScalingRule, station_rate

BASE_URL = "https://nte-db.pages.dev"
SKILL_SLOTS = {"1": "Basic Attack", "2": "Redirect Skill", "3": "Ultimate", "4": "Support Skill"}


def _locale_key(ref: dict[str, Any] | None) -> str:
    if not isinstance(ref, dict):
        return ""
    if ref.get("$type") == "richText":
        ref = ref.get("ref") or {}
    if not isinstance(ref, dict) or ref.get("$type") != "loc" or not ref.get("key"):
        return ""
    return f"{ref['ns']}.{ref['key']}" if ref.get("ns") else ref["key"]


def _zh(ref: dict[str, Any] | None, locale: dict[str, str], params: tuple[str, ...] = ()) -> str:
    key = _locale_key(ref)
    raw = locale.get(key, "") if key else ""
    if not isinstance(raw, str):
        return ""
    if key == "Exe_SkillDes.GA_Exe_star2_name" and raw == "define X/Y":
        return "定义 X/Y"
    for index, value in enumerate(params):
        if re.fullmatch(r"[\d,.]+%?", value):
            raw = raw.replace(f"{{{index}}}", value)
    text = re.sub(r"<[^>]+>", "", unescape(raw)).replace("Boss", "首领")
    text = re.sub(r"\s+(?=[，。、？！：；])|(?<=[。！？])\s+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text == "Exe":
        return text
    if not has_cjk(text) or detect_english_leak(text) or re.search(r"[\u3040-\u30ff{}]", text):
        return ""
    return text


def _asset(path: str | None, prefix: str, *, stem: str = "") -> str:
    # 仅接受站内 WebP，保留版本参数供 .url_manifest.json 判定刷新。
    if not isinstance(path, str) or not path.startswith(f"/assets/{prefix}/"):
        return ""
    if not re.fullmatch(r"/assets/[\w/-]+\.webp(?:\?v=[\w-]+)?", path):
        return ""
    if stem and path.split("?")[0] != f"/assets/{prefix}/{stem}.webp":
        return ""
    return BASE_URL + path


def _backgrounds(char: dict, asset_id: str) -> tuple[str, str]:
    """只取归属当前角色的独立场景层，不能将含人物的预览图当成背景。"""
    base = _asset((char.get("awakeningVisual") or {}).get("background"),
                  "characters/awakening-backgrounds", stem=asset_id)
    for skin in char.get("skins") or []:
        sid = skin.get("id") or ""
        if skin.get("characterId") != asset_id or not re.fullmatch(rf"Fashion_{asset_id}_\w+", sid):
            continue
        layers = (skin.get("banner") or {}).get("composition") or {}
        image = (layers.get("background") or {}).get("image")
        scene = _asset(image, f"characters/costume-banners/{sid}", stem="background")
        if scene:
            return scene, base
    return base, ""


def _cost_totals(rows: list[dict], locale: dict, prefix: str) -> list[dict]:
    totals: dict[str, dict] = {}
    for row in rows:
        if not row.get("costs"):
            return []
        for item in row["costs"]:
            item_id = item.get("id")
            name = _zh(item.get("name"), locale)
            amount = item.get("amount")
            if not item_id or not name or type(amount) is not int or amount <= 0:
                return []
            entry = totals.setdefault(item_id, {
                "name": name, "count": 0, "rarity": 0,
                "icon_url": _asset(item.get("icon"), prefix),
            })
            if entry["name"] != name:
                return []
            entry["count"] += amount
    return [totals[k] for k in sorted(totals, key=lambda k: k == "gold")]


def _materials(char: dict, locale: dict, skills: dict[str, dict], asset_id: str) -> dict:
    """突破不含角色经验，技能只计四个可升级技能。缺阶段或等级时不展示部分和。"""
    mats: dict[str, Any] = {"ascension": [], "skill_upgrade": []}
    steps = {}
    rows = [r for r in (char.get("growth") or {}).get("breakthroughs") or [] if r.get("stage") != 0]
    if (all(type(r.get("stage")) is int for r in rows)
            and sorted(r["stage"] for r in rows) == list(range(1, 7))):
        prefix = f"items/breakthrough/{asset_id}"
        mats["ascension"] = _cost_totals(rows, locale, prefix)
        mats["ascension_note"] = "1 至 6 阶突破合计，不含角色升级消耗"
        steps["ascension"] = {"突破": [counts(_cost_totals([row], locale, prefix))
                                      for row in sorted(rows, key=lambda r: r["stage"])]}
    if skills.keys() == NTE_SKILLS.keys():
        costs, levels_by_slot = [], {}
        prefix = f"items/skills/{asset_id}"
        for slot, skill in skills.items():
            levels = skill.get("levelCosts") or []
            pairs = [(r.get("fromLevel"), r.get("toLevel")) for r in levels]
            if (not all(type(i) is int and type(j) is int for i, j in pairs)
                    or sorted(pairs) != [(i, i + 1) for i in range(1, 10)]):
                break
            costs.extend(levels)
            levels_by_slot[NTE_SKILLS[slot]] = [
                counts(_cost_totals([row], locale, prefix)) for row in sorted(levels, key=lambda r: r["toLevel"])
            ]
        else:
            mats["skill_upgrade"] = _cost_totals(costs, locale, prefix)
            mats["skill_upgrade_note"] = "四项技能各从 1 级升至 10 级的总消耗"
            steps["skill_upgrade"] = levels_by_slot
    attach_steps("nte", mats, steps)
    return mats


def parse_profile(
    char: dict, locale: dict, *, name: str, cid: str,
    lookup_rate: Callable[[str, str, ScalingRule], str] | None = None,
) -> dict:
    """目录、详情的简中名称和 ID 均须一致。零的游戏内简称与 BWIKI 标题不同。"""
    if char.get("id") != cid or char.get("implementationStatusRaw") != "implemented":
        return {}
    if _zh(char.get("name"), locale) != ("零" if name == "异能者·零" else name):
        return {}
    # 主角详情使用合并 ID，图片仍按所展示的具体形象 ID 分组。
    asset_id = cid
    if cid == "zero":
        variants = [v["id"] for v in char.get("variants") or []
                    if v.get("id") and v.get("portrait") == char.get("portrait")]
        if len(variants) != 1 or not variants[0].isdigit():
            return {}
        asset_id = variants[0]
    ability = ((char.get("profile") or {}).get("biography") or {}).get("abilityName")
    title = [_zh(ref, locale) for ref in (char.get("group"), ability)]
    guide = char.get("cultivationGuide") or {}
    plans = guide.get("plans") or []
    plan = max(plans, key=lambda x: x.get("characterLevel", 0), default={})
    targets = {s["id"]: s.get("recommendLevel") for s in plan.get("skills") or [] if s.get("id")}
    profile: dict[str, Any] = {
        "name": name, "id": cid,
        "title": " · ".join(t for t in title if t and t != "无"),
        "description": _zh(char.get("description"), locale),
        "tags": [_zh(t.get("label"), locale) for t in char.get("tags") or []],
        "element": _zh(char.get("element"), locale),
        "rarity_grade": _zh(char.get("quality"), locale).removesuffix("级"),
        "element_icon": _asset(char.get("elementIcon"), "elements"),
        "portrait": _asset(char.get("portrait"), "characters/portraits", stem=asset_id),
        "skills": {}, "passives": [], "awakenings": [], "resonances": [],
    }
    profile["background"], profile["background_fallback"] = _backgrounds(char, asset_id)
    levels = (char.get("stats") or {}).get("levels") or []
    cap = next((r for r in levels if r.get("level") == 80 and r.get("breakthrough") == 6), {})
    values = cap.get("values") or {}
    profile["base_stats"] = {
        label: values[key] for key, label in (
            ("HPMaxBase", "生命值"), ("AtkBase", "攻击力"), ("DefBase", "防御力"),
            ("CritBase", "暴击率"), ("CritDamageBase", "暴击伤害")
        ) if values.get(key) and re.fullmatch(r"[\d,.]+%?", str(values[key]))
    }
    skills: dict[str, dict] = {}
    for skill in char.get("skills") or []:
        slot = SKILL_SLOTS.get((skill.get("category") or {}).get("key"))
        if not slot:
            continue
        if slot in skills:
            return {}
        skills[slot] = skill
        level = targets.get(skill.get("id"))
        profile["skills"][slot] = {
            "name": _zh(skill.get("name"), locale),
            "summary": _zh(skill.get("summary"), locale),
            "level_target": f"Lv.{level}" if isinstance(level, int) and 1 <= level <= 10 else "",
            "icon_url": _asset(skill.get("icon"), f"skills/{asset_id}", stem=skill.get("id")),
        }
    for trait in char.get("traits") or []:
        if (trait.get("type") or {}).get("key") == "Passive":
            profile["passives"].append({
                "name": _zh(trait.get("name"), locale), "summary": _zh(trait.get("summary"), locale),
                "icon_url": _asset(trait.get("icon"), f"skills/{asset_id}", stem=trait.get("id")),
            })
    # 共鸣与普通觉醒交错出现，并共用 order=3/6，不能用数组位置绑定。
    seen = set()
    for effect in char.get("awakening") or []:
        key, n = effect.get("id"), effect.get("order")
        if n in (3, 6) and key == f"resonance_{n}" and effect.get("awakeningLevel") == n:
            group, label = "resonances", f"{n}觉共鸣"
        elif n in range(1, 7) and key == f"Effect{n}":
            group, label = "awakenings", f"{n}觉"
        else:
            continue
        if key in seen:
            return {}
        seen.add(key)
        title = _zh(effect.get("title"), locale)
        desc = effect.get("description")
        summary = _zh(desc, locale)
        if title and not summary:
            loc = _locale_key(desc)
            rule = RULES.get((cid, key, loc))
            raw = locale.get(loc)
            if rule and isinstance(raw, str):
                plain = re.sub(r"<[^>]+>", "", unescape(raw))
                if plain.count(rule.phrase) == 1 and plain.count("{") == 1:
                    rate = lookup_rate(key, title, rule) if lookup_rate else ""
                    replacement = rule.at_level_10.format(rate) if rate else rule.without_table
                    summary = _zh(desc, {loc: plain.replace(rule.phrase, replacement)})
                    if summary:
                        profile["rate_source" if rate else "rate_pending"] = True
        if not title or not summary:
            continue
        profile[group].append({
            "node": label, "node_num": n,
            "title": title, "summary": summary,
            "icon_url": _asset(effect.get("icon"), f"awakening/{asset_id}", stem=key),
        })
    for key in ("awakenings", "resonances"):
        profile[key].sort(key=lambda item: item["node_num"])
    profile["materials"] = _materials(char, locale, skills, asset_id)
    return profile


class NteProfiles:
    """每轮同步只加载一次索引与语言包，详情仅按所选角色请求。"""

    def __init__(self, cache_dir: Path, get_text: Callable, proxy: str | None = None):
        self.cache = cache_dir / "nte_db"
        self.get_text = get_text
        self.proxy = proxy
        self.tables: dict[str, dict] = {}

    def _load(self, key: str, validate: Callable, *, shared: bool = True) -> dict:
        if key in self.tables:
            return self.tables[key]
        file = self.cache / f"{key}.json"
        result = {}
        for attempt in range(3):
            try:
                text = self.get_text(f"{BASE_URL}/data/{key}.json", proxy=self.proxy, timeout=10)
                data = json.loads(text)
                if isinstance(data, dict) and validate(data):
                    result = data
                    break
            except Exception as exc:
                if not is_retryable_http_error(exc):
                    break
            if attempt < 2:
                time.sleep(0.5 * 2**attempt)
        if result:
            try:
                save_cached_dict(file, result)
            except OSError as exc:
                print(f"[WARN] NTE DB {key} 缓存写入失败: {exc}")
        else:
            cached = load_cached_dict(file) or {}
            try:
                if cached and validate(cached):
                    result = cached
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                pass
        if shared and result:
            self.tables[key] = result
        return result

    def _rate(self, cid: str, name: str, node: str, title: str, rule: ScalingRule) -> str:
        """只在简中描述有已确认的动态倍率时补查，按角色、节点、标题和列名回退。"""
        cache = self.cache / "rates" / f"{cid}_{node}.json"
        identity = [cid, name, node, title, rule.widget, rule.column]
        for attempt in range(2):
            try:
                page = self.get_text(f"https://www.ntestation.com/{quote(name)}", proxy=self.proxy, timeout=7)
                rate = station_rate(page, name, node, title, rule)
            except (OSError, HTTPException, ValueError) as exc:
                if not attempt and is_retryable_http_error(exc):
                    time.sleep(1)
                    continue
                break
            if rate:
                try:
                    save_cached_dict(cache, {"identity": identity, "rate": rate})
                except OSError as exc:
                    print(f"[WARN] {name} 的倍率缓存写入失败: {exc}")
                return rate
            break
        cached = load_cached_dict(cache) or {}
        rate = str(cached.get("rate", ""))
        if cached.get("identity") == identity and re.fullmatch(r"\d{1,6}(?:\.\d{1,3})?", rate) and float(rate) > 0:
            return rate
        return ""

    def _index(self, name: str) -> dict:
        def valid(data: dict) -> bool:
            rows = data.get(name)
            return isinstance(rows, list) and bool(rows) and all(isinstance(row, dict) for row in rows)

        return self._load(f"core/{name}", valid)

    def load_roster(self) -> tuple[dict, dict]:
        locale = self._load("locales/zh-CN", lambda d: any(k.startswith("ST_Player.") for k in d))
        catalog = self._index("characters")
        if not locale or not catalog:
            raise RuntimeError("NTE DB 简中词典或角色索引在线及缓存均不可用")
        return locale, catalog

    def fetch(self, name: str) -> dict:
        locale, catalog = self.load_roster()
        target = "零" if name == "异能者·零" else name
        ids = [c.get("id") for c in catalog["characters"] if c.get("implementationStatusRaw") == "implemented"
               and _zh(c.get("name"), locale) == target]
        if len(ids) != 1 or not re.fullmatch(r"[0-9]+|zero", ids[0] or ""):
            return {}
        cid = ids[0]

        def matches(data: dict) -> bool:
            c = data.get("character") or {}
            return (c.get("id") == cid and c.get("implementationStatusRaw") == "implemented"
                    and _zh(c.get("name"), locale) == target and bool(c.get("skills") and c.get("awakening")))

        detail = self._load(f"core/characters/{cid}", matches, shared=False)
        return parse_profile(
            detail.get("character") or {}, locale, name=name, cid=cid,
            lookup_rate=lambda node, title, rule: self._rate(cid, name, node, title, rule),
        )

    def teammate_icons(self) -> dict[str, str]:
        """只用已加载的简中目录核实队友。无需国际服建档，不给阶段一新增条目。"""
        locale = self.tables.get("locales/zh-CN") or {}
        entries = (self.tables.get("core/characters") or {}).get("characters") or []
        found: dict[str, list[str]] = {}
        for row in entries:
            if not isinstance(row, dict) or row.get("implementationStatusRaw") != "implemented":
                continue
            name, cid = _zh(row.get("name"), locale), row.get("id")
            if not name or not isinstance(cid, str) or not cid.isdigit():
                continue
            url = _asset(row.get("likeabilityIcon"), "characters/likeability", stem=cid)
            found.setdefault(name, []).append(url)
        return {name: icons[0] for name, icons in found.items() if len(icons) == 1 and icons[0]}

    def arc_class_icon(self, label: str) -> str:
        """未有推荐弧盘时，从已知类型取唯一图标，不借用其他角色的装备推荐。"""
        locale = self.tables.get("locales/zh-CN") or {}
        if not locale or not label:
            return ""
        entries = self._index("forks").get("forks") or []
        icons = {_asset(a.get("forkTypeIcon"), "forks/types") for a in entries
                 if _zh(a.get("forkType"), locale) == label}
        icons.discard("")
        return icons.pop() if len(icons) == 1 else ""

    def arc(self, name: str, level: str) -> dict:
        """按中文全名与混频等级取弧盘效果，避免把混频 1 的描述配到混频 5。"""
        locale = self.tables.get("locales/zh-CN") or {}
        entries = self._index("forks").get("forks") or []
        matches = [a for a in entries if _zh(a.get("name"), locale) == name]
        if len(matches) != 1 or not re.fullmatch(r"fork_\w+", matches[0].get("id") or ""):
            return {}
        item = matches[0]
        fid = item["id"]
        result = {
            "arc_class": _zh(item.get("forkType"), locale),
            "icon_url": _asset(item.get("icon"), "forks/icons"),
            "class_icon": _asset(item.get("forkTypeIcon"), "forks/types"),
        }
        if not level:
            # 国服对比表已单独复核效果，只取索引中的图标，不请求每把弧盘的完整详情。
            return result

        def valid(data: dict) -> bool:
            fork = data.get("fork") or {}
            return fork.get("id") == fid and _zh(fork.get("name"), locale) == name and bool(fork.get("starEffects"))

        fork = self._load(f"core/forks/{fid}", valid).get("fork") or {}
        for effect in fork.get("starEffects") or []:
            if str(effect.get("star")) != level:
                continue
            values = tuple(
                next((v.get("display", "") for v in param.get("values") or [] if str(v.get("level")) == level), "")
                for param in effect.get("parameters") or []
            )
            result["desc"] = _zh(effect.get("description"), locale, values)
            break
        return result

"""星铁 Prydwen 角色攻略。按同一页的身份、推荐表和实战队伍读取 RSC。"""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.parse import unquote, urlsplit

from ...aliases import normalize_key
from ...dict_cache import is_retryable_http_error
from ...models import CatalogEntry
from ...quality import character_slot, detect_english_leak, has_cjk
from ..hoyo_catalog import trailblazer_ids
from ..zzz.sources import _extract_rsc_payload_text, http_get_text

_BASE = "https://www.prydwen.gg/star-rail/characters/"
_CDN = "https://cdn.prydwen.gg/images/honkai-star-rail/"
_TEXT_ROW = re.compile(rb"[0-9a-f]+:T([0-9a-f]+),")
_PATHS = {
    "Rogue": ("巡猎", "Hunt"), "Knight": ("存护", "Preservation"),
    "Shaman": ("同谐", "Harmony"), "Warlock": ("虚无", "Nihility"),
    "Warrior": ("毁灭", "Destruction"), "Priest": ("丰饶", "Abundance"),
    "Mage": ("智识", "Erudition"), "Memory": ("记忆", "Remembrance"),
    "Elation": ("欢愉", "Elation"), "Finality": ("终末", "Finality"),
}
_ELEMENTS = {
    "Physical": "物理", "Fire": "火", "Ice": "冰", "Lightning": "雷",
    "Wind": "风", "Quantum": "量子", "Imaginary": "虚数",
}
_ROLES = {"Main DPS": "主输出", "Sub DPS": "副输出", "Support": "辅助",
          "Healer": "治疗", "Shielder": "护盾", "Amplifier": "增伤"}
# 仅列已对照的跨站差异，不能按英文名的部分词或不带形态的名字猜测。
_SLUGS = {
    "1112": "topaz", "1213": "imbibitor-lunae", "1224": "march-7th-swordmaster",
    "1507": "blade-mortenax",
}
_EN_NAMES = {
    "1224": "March 7th • The Hunt", "1225": "Tingyun • Fugue",
    "1413": "March 7th • Evernight", "1511": "Aha",
}


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


@dataclass(frozen=True)
class Hero:
    name: str
    avatar_id: str
    slug: str
    en_name: str
    element: str
    path: str
    rarity: int

    def matches(self, row: dict) -> bool:
        return (self.slug == row.get("slug") and _key(row.get("name")) == _key(self.en_name)
                and row.get("element") == self.element and row.get("path") == self.path
                and str(self.rarity) == str(row.get("rarity"))
                and row.get("isReleased") is True and row.get("upcoming") is False)


def _hero(entry: CatalogEntry, avatars: dict[str, dict]) -> Hero | None:
    aid = str(entry.raw.get("avatar_id") or "")
    row = avatars.get(aid)
    if entry.is_preview is not False or not aid.isdigit() or not row or str(row.get("id")) != aid:
        return None
    types = row.get("types") or {}
    cn_path, path = _PATHS.get(types.get("pathType"), ("", ""))
    element = types.get("combatType")
    if element == "Thunder":
        element = "Lightning"
    if (not path or cn_path != entry.raw.get("path") or element not in _ELEMENTS
            or _ELEMENTS[element] != entry.element or row.get("rank") != entry.rarity):
        return None
    cn = re.sub(r"</?unbreak>", "", str(row.get("name") or ""))
    en = re.sub(r"</?unbreak>", "", str(row.get("route") or ""))
    if not en or en.startswith("$"):
        return None
    if entry.raw.get("en_name") and _key(re.sub(r"</?unbreak>", "", entry.raw["en_name"])) != _key(en):
        return None
    if aid == "1224" and cn == "三月七":
        cn = "仙舟三月七"
    if cn == "开拓者" and en == "Trailblazer":
        ids = trailblazer_ids(cn_path, entry.element)
        if aid not in ids:
            return None
        cn = f"开拓者·{cn_path}（{'男' if aid == ids[0] else '女'}）"
        en = f"Trailblazer • {path}"
    if normalize_key(cn) != normalize_key(entry.name):
        return None
    en = _EN_NAMES.get(aid, en)
    slug = _SLUGS.get(aid, re.sub(r"[^a-z0-9]+", "-", en.lower()).strip("-"))
    return Hero(entry.name, aid, slug, en, element, path, entry.rarity) if slug else None


def _walk(value: Any) -> Iterator[dict]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _nodes(html: str) -> list[dict]:
    """T 记录长度为 UTF-8 字节数，正文可跨行，下一条记录可紧跟正文末尾。"""
    payload = _extract_rsc_payload_text(html).encode("utf-8")
    result = []
    gear_views = {}
    pos = 0
    while pos < len(payload):
        marker = _TEXT_ROW.match(payload, pos)
        if marker:
            pos = marker.end() + int(marker[1], 16)
            continue
        end = payload.find(b"\n", pos)
        line = payload[pos:end if end >= 0 else None]
        record, _, data = line.partition(b":")
        if re.fullmatch(rb"[0-9a-f]+", record) and data.startswith((b"[", b"{")):
            try:
                root = json.loads(data)
            except ValueError:
                pass
            else:
                result.extend(_walk(root))
                # 部分光锥把叠影说明另存为 $L 引用。只展开这一层纯展示节点。
                if (isinstance(root, list) and len(root) == 4 and isinstance(root[3], dict)
                        and _class(root[3], "hsr-gear-item") and not any("card" in n for n in _walk(root))):
                    gear_views["$L" + record.decode()] = root
        if end < 0:
            break
        pos = end + 1
    for node in result:
        ref = node.get("children")
        if "card" in node and isinstance(ref, str) and ref in gear_views:
            node["children"] = gear_views[ref]
    return result


def _class(node: dict, name: str) -> bool:
    return name in str(node.get("className") or "").split()


def _gear_item(gear: dict, row: dict, hero: Hero, nodes: list[dict]) -> dict:
    name = row.get("name")
    if not has_cjk(name) or detect_english_leak(name):
        return {}
    slug = str(gear.get("slug") or "")
    if not re.fullmatch("[a-z0-9-]+", slug) or _key(gear.get("name")) != _key(slug):
        return {}
    data = gear.get("data") or {}
    item = {"name": name}
    if "rank" in row:
        category = "light-cones"
        rank = row["rank"]
        path = _PATHS.get((row.get("types") or {}).get("pathType"))
        if (not path or path[1] != hero.path or data.get("path") != hero.path
                or rank not in (3, 4, 5) or data.get("rarity") != f"{rank}-star"):
            return {}
        item["rarity"] = rank
        for node in nodes:
            if _class(node, "hsr-gear-badge") and re.fullmatch(r"S[1-5]", str(node.get("children"))):
                item["note"] = f"叠影{node['children'][1]}阶"
    else:
        category = "relics"
        planar = row.get("isPlanarSuit")
        if (not isinstance(planar, bool) or data.get("type") != ("planetary" if planar else "relic")
                or not any(_class(n, "set-count-1") for n in nodes)):
            return {}
        item.update(kind="位面饰品" if planar else "隧洞遗器", pieces=2 if planar else 4)
    link = "light-cones" if category == "light-cones" else "relic-sets"
    if any(n.get("href") != f"/star-rail/{link}/{slug}" or _key(n.get("children")) != _key(slug)
           for n in nodes if _class(n, "hsr-gear-name")):
        return {}
    # 仅收下对应推荐格中实际出现且文件名与条目标识一致的图片。
    url = f"{_CDN}{category}/{slug}.webp"
    if gear.get("thumbnailUrl") == url or any(n.get("src") == url for n in nodes):
        item["icon_url"] = url
    return item


def _recommendations(items: list[dict], hero: Hero, equipment: dict, relics: dict) -> dict:
    indexes = {}
    for key, group in (("lightCone", equipment), ("relicSet", relics)):
        index = defaultdict(list)
        for row in group.values():
            if isinstance(row, dict) and row.get("route"):
                index[_key(row["route"])].append(row)
        indexes[key] = index
    result = {"weapons": [], "sets": []}
    for cell in items:
        if not _class(cell, "item-cell"):
            continue
        nodes = list(_walk(cell))
        cards = [n for n in nodes if n.get("kind") in ("light-cone", "relic-set")]
        if len(cards) != 1:  # 不能把 2+2 一组拆作两套四件套。
            continue
        is_cone = cards[0]["kind"] == "light-cone"
        key = "lightCone" if is_cone else "relicSet"
        gear = cards[0].get(key)
        if not isinstance(gear, dict):
            continue
        rows = indexes[key].get(_key(gear.get("name")), [])
        if len(rows) != 1 or ("rank" in rows[0]) != is_cone:
            continue
        item = _gear_item(gear, rows[0], hero, nodes)
        target = result["weapons" if is_cone else "sets"]
        if item and not any(item["name"] == old["name"] for old in target):
            target.append(item)
    return result


_STATS = {name.casefold(): label for name, label in {
    "CRIT Rate": "暴击率", "CRIT DMG": "暴击伤害", "ATK%": "攻击力百分比", "ATK": "攻击力",
    "SPD": "速度", "Speed": "速度", "HP%": "生命值百分比", "HP": "生命值",
    "DEF%": "防御力百分比", "DEF": "防御力", "Effect Hit Rate": "效果命中",
    "Effect RES": "效果抵抗", "EFF RES": "效果抵抗", "Break Effect": "击破特攻", "Energy Regen Rate": "能量恢复效率",
    "Energy Regeneration Rate": "能量恢复效率", "Outgoing Healing Boost": "治疗量加成",
    "Healing Boost": "治疗量加成", "Healing": "治疗量加成", "Outgoing Healing": "治疗量加成",
    **{f"{element} DMG": f"{name}属性伤害" for element, name in _ELEMENTS.items()},
}.items()}
_SLOTS = {"Body": "躯干", "Feet": "脚部", "Planar Sphere": "位面球", "Link Rope": "连结绳"}
_SKILLS = {
    "ultimate": "终结技", "ult": "终结技", "basic": "普攻", "basic atk": "普攻", "talent": "天赋",
    "skill": "战技", "memosprite skill": "忆灵技", "memosprite talent": "忆灵天赋", "elation skill": "欢愉技",
    "memo skill": "忆灵技", "memo talent": "忆灵天赋",
}


def _stat(text: str) -> str:
    parts = []
    for value in re.split(r"\s*([>=/≥]|\bor\b)\s*", text.strip().casefold().replace(">=", "≥")):
        if value in (">", "=", "/", "≥", "or"):
            parts.append("/" if value == "or" else value)
        elif cn := _STATS.get(value) or _STATS.get(value.removesuffix("%")):
            parts.append(cn)
        else:
            return ""
    return " ".join(parts)


def _panel_stat(panel: dict) -> str:
    """同格的加粗项须有明确的并列或比较关系，注释和其他格子不参与补全。"""
    parts = []
    for child in panel.get("children") or []:
        if isinstance(child, str):
            op = child.strip().casefold().replace(">=", "≥")
            if not op:
                continue
            if len(parts) % 2 == 0 or op not in ("or", "/", "=", ">", "≥"):
                return ""
            parts.append("/" if op == "or" else op)
        elif (isinstance(child, list) and len(child) == 4 and child[1] == "strong"
              and isinstance(child[3], dict)):
            value = child[3].get("children")
            if len(parts) % 2 or not isinstance(value, str) or not (stat := _stat(value)):
                return ""
            parts.append(stat)
    return " ".join(parts) if len(parts) % 2 else ""


def _priority(text: str, nodes: list[dict], hero: Hero) -> list[list[str]]:
    # 忆灵图标在角色编号前加 1。开拓者的共用说明可能采用同命途另一性别的图标。
    owners = {hero.avatar_id}
    if hero.name.startswith("开拓者·"):
        path = next((cn for cn, en in _PATHS.values() if en == hero.path), "")
        ids = trailblazer_ids(path, _ELEMENTS.get(hero.element, ""))
        if hero.avatar_id not in ids:
            return []
        owners.update(ids)
    for n in nodes:
        if not (src := n.get("src")):
            continue
        # CDN 版本参数不属于文件名。技能图一旦出现，就要能核对所属角色。
        try:
            path = unquote(urlsplit(str(src)).path)
        except ValueError:
            return []
        _, folder, filename = ("/" + path).partition("/skills/")
        if not folder:
            continue
        m = re.fullmatch(r"(1?)([0-9]{4})[0-9]{2}\.webp", filename)
        if not m or m[2] not in owners or (m[1] and hero.path != "Remembrance"):
            return []
    groups = [[_SKILLS.get(s.strip()) for s in group.split("=")]
              for group in re.split(r">=|[>≥]", text.casefold())]
    slots = [s for group in groups for s in group]
    if (("欢愉技" in slots and hero.path != "Elation")
            or ({"忆灵技", "忆灵天赋"}.intersection(slots) and hero.path != "Remembrance")):
        return []
    return groups if len(slots) > 1 and all(slots) and len(set(slots)) == len(slots) else []


def _build(items: list[dict], hero: Hero) -> dict:
    result = {}
    for panel in items:
        label = panel.get("aria-labelledby")
        if label not in ("hsr-priority-skills", "hsr-priority-substats"):
            continue
        nodes = list(_walk(panel))
        for node in nodes:
            if not _class(node, "hsr-priority-strip"):
                continue
            text = str(node.get("aria-label") or "").strip().replace(">=", "≥")
            if label == "hsr-priority-skills":
                if "priority" not in result:
                    result["priority"] = _priority(text, nodes, hero)
                    # 保留原文限定，合卡时不为“≥”强行编排唯一数字名次。
                    if result["priority"] and "≥" in text:
                        parts = re.split(r"\s*([>≥=])\s*", text.casefold())
                        result["priority_text"] = " ".join(_SKILLS.get(s, s) for s in parts)
            else:
                stats = [_stat(s) for s in text.split(">")]
                if all(stats):
                    result.setdefault("sub_stats", stats)
    # 同一角色可能提供多套配装，只展示第一组，不能把不同方案的槽位拼到一起。
    build = next((b for b in items if _class(b, "hsr-main-stat-build")), {})
    main = []
    for row in _walk(build):
        if not _class(row, "hsr-main-stat-row"):
            continue
        nodes = list(_walk(row))
        slots = [_SLOTS[n["children"]] for n in nodes
                 if isinstance(n.get("children"), str) and n["children"] in _SLOTS]
        panels = [n for n in nodes if _class(n, "hsr-main-stat-panel")]
        if len(slots) == len(panels) == 1 and (stat := _panel_stat(panels[0])):
            main.append({"slot": slots[0], "stat": stat})
    result["main_stats"] = main
    return result


def _teams(items: list[dict], hero: Hero, available: dict[str, str]) -> list[dict]:
    modes = {"moc": "混沌回忆", "pf": "虚构叙事", "as": "末日幻影", "aa": "异相仲裁"}
    teams = []
    seen = set()

    def add(members: list, tag: str) -> bool:
        if not isinstance(members, list) or len(members) != 4 or hero.slug not in members:
            return False
        names = [available.get(s) for s in members if isinstance(s, str)]
        if len(names) != 4 or not all(names) or len({character_slot("hsr", n) for n in names}) != 4:
            return False
        key = frozenset(names)
        if key in seen:
            return False
        seen.add(key)
        teams.append({"members": [{"name": n} for n in names], "tag": tag})
        return True

    for node in items:
        if not node.get("portraits") or _key(node.get("name")) != _key(hero.en_name):
            continue
        for mode in node.get("modes") or []:
            if not isinstance(mode, dict) or mode.get("key") not in modes:
                continue
            for row in mode.get("rows") or []:
                if isinstance(row, dict) and add(row.get("members"), modes[mode["key"]]):
                    break
    if len(teams) < 4:
        for team in items:
            if _class(team, "hsr-team-row"):
                slugs = [str(n.get("href") or "").removeprefix("/star-rail/characters/")
                         for n in _walk(team) if _class(n, "hsr-team-member")]
                add(slugs, "编辑推荐")
    return teams[:4]


def _parse(items: list[dict], hero: Hero, candidates: list[Hero], equipment: dict, relics: dict) -> dict:
    urls = {str(n.get("href") or "").rstrip("/") for n in items if n.get("rel") == "canonical"}
    if urls != {_BASE + hero.slug}:
        return {}
    players = [n for n in items if "unitId" in n and n.get("slug")]
    owners = [n for n in players if n["slug"] == hero.slug]
    titles = []
    for node in items:
        crumbs = node.get("breadcrumb")
        if isinstance(crumbs, list) and crumbs and isinstance(crumbs[-1], dict):
            titles.append(crumbs[-1].get("label"))
        if _class(node, "hsr-build-card-title"):
            title = node.get("children")
            if isinstance(title, list) and len(title) == 2 and title[1] == " Investment Priority":
                titles.append(title[0])
            elif isinstance(title, str) and title.endswith(" Light Cone Ranking"):
                titles.append(title.removesuffix(" Light Cone Ranking"))
    if (len(owners) != 1 or not hero.matches(owners[0]) or not titles
            or any(_key(t) != _key(hero.en_name) for t in titles)):
        return {}
    names = defaultdict(set)
    for candidate in candidates:
        if any(candidate.matches(row) for row in players):
            name = re.sub(r"（[男女]）$", "", candidate.name)
            names[candidate.slug].add(name)
    available = {slug: next(iter(values)) for slug, values in names.items() if len(values) == 1}
    available[hero.slug] = hero.name
    return {
        **_recommendations(items, hero, equipment, relics),
        **_build(items, hero),
        "teams": _teams(items, hero, available),
        "role": _ROLES.get(owners[0].get("defaultRole"), ""),
        "en_name": hero.en_name,
        "url": _BASE + hero.slug,
    }


def prydwen(entry: CatalogEntry, catalog: list[CatalogEntry], avatars: dict, equipment: dict,
            relics: dict, proxy: str | None) -> dict:
    hero = _hero(entry, avatars)
    if not hero:
        return {}
    candidates = [target for e in catalog if (target := _hero(e, avatars))]
    deadline = time.monotonic() + 15
    for attempt in range(3):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            html = http_get_text(_BASE + hero.slug, headers={"Referer": "https://www.prydwen.gg/"},
                                 proxy=proxy, timeout=remaining)
            nodes = _nodes(html)
            if any("unitId" in n for n in nodes):
                return _parse(nodes, hero, candidates, equipment, relics)
        except Exception as exc:
            if not is_retryable_http_error(exc):
                raise
        delay = 0.5 * 2**attempt
        if attempt < 2 and deadline - time.monotonic() > delay:
            time.sleep(delay)
    return {}

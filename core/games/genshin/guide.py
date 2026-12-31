"""原神攻略。简易配装只取同一流派，队伍只认独立的四人名单。"""

from __future__ import annotations

import json
import re
import time
from functools import lru_cache
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from ...aliases import AliasResolver
from ...bwiki import is_bwiki_retryable_error, wait_bwiki_slot
from ...dict_cache import is_retryable_http_error, load_cached_dict, save_cached_dict
from ...models import CatalogEntry
from ...quality import character_slot, detect_english_leak, has_cjk
from ..hoyo_profile import valid_wiki
from ..hoyo_quality import GENSHIN_TEAM_ROLES, genshin_build_position
from ..zzz.sources import clean_html_text, http_get_json, http_get_text
from . import traveler as traveler_guide

_WIKI = "https://wiki.biligame.com/ys/"
_BUILDS = "https://genshin-builds.com/cn/character/"
_OBC = "https://baike.mihoyo.com/ys/obc/content/"
_WEAPONS = ("https://act-api-takumi-static.mihoyo.com/common/blackboard/ys_obc/v1/"
            "home/content/list?app_sn=ys_obc&channel_id=5")
_TRAVELER = traveler_guide.TRAVELER
_ELEMENTS = dict(zip("风岩雷草水火冰", ("anemo", "geo", "electro", "dendro", "hydro", "pyro", "cryo")))
_SKILL = r"(?:普通攻击|元素战技|元素爆发)"
_SLOTS = {"沙": "时之沙", "杯": "空之杯", "头": "理之冠"}
_ITEM = re.compile(r"(?!.*(?:待补|暂无|未完成|占位|武器名称|圣遗物名称))[\u4e00-\u9fff「」·]{1,32}")


def _get(url: str, proxy: str | None, *, wiki: bool = False, html: bool = False) -> Any:
    headers = {"Referer": _WIKI if wiki else _BUILDS if html else _OBC}
    for attempt in range(2):
        if wiki:
            wait_bwiki_slot(1.6)
        try:
            getter = http_get_text if html else http_get_json
            return getter(url, proxy=proxy, headers=headers, timeout=9.0)
        except Exception as exc:
            if attempt or not (is_bwiki_retryable_error(exc) if wiki else is_retryable_http_error(exc)):
                raise
            time.sleep(2 if wiki else 0.6)


def _weapon_index(cache_dir: Path, proxy: str | None) -> dict:
    """武器星级只能来自逐项核实的国服武器目录。该补充源不可用时仍可展示原攻略。"""
    path = cache_dir / "genshin_weapons.json"
    cached = load_cached_dict(path) or {}
    try:
        if cached and 0 <= time.time() - path.stat().st_mtime < 86400:
            return cached
        response = _get(_WEAPONS, proxy)
        if response.get("retcode") != 0:
            return cached
        channel, = response["data"]["list"]
        if str(channel["id"]) != "5" or channel["name"] != "武器":
            return cached
        items = {}
        for row in channel["list"]:
            name = row["title"]
            if name in items:
                raise ValueError("同名武器无法核对")
            if not _ITEM.fullmatch(name) or row.get("corner_mark") != "None":
                continue
            try:
                tags = json.loads(json.loads(row["ext"])["c_5"]["filter"]["text"])
                kind, = [v.split("/", 1)[1] for v in tags if v.startswith("武器类型/")]
                stars, = [v.split("/", 1)[1] for v in tags if v.startswith("武器星级/")]
                if not re.fullmatch("[一二三四五]星", stars):
                    continue
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            items[name] = {"id": str(row["content_id"]), "type": kind, "icon": row.get("icon"),
                           "rarity": "一二三四五".index(stars[0]) + 1}
        if items:
            cached.update(items)
            save_cached_dict(path, cached)
    except Exception as exc:
        print(f"[WARN] 原神武器目录补查失败，沿用可用资料：{exc}")
    return cached


def _text(raw: str) -> str:
    """只展开简易配装中的纯文本，不向卡片传递模板、链接或未填占位。"""
    text = re.sub(r"\{\{颜色\|[^{}|]+\|([^{}|]+)\}\}", r"\1", raw)
    text = re.sub(r"\{\{(?:效果|图标/攻略)\|([^{}|]+)\}\}", r"\1", text)
    text = re.sub(r"\[\[(?:[^]|]+\|)?([^]|]+)]]", r"\1", text)
    text = unescape(re.sub(r"<[^>]+>|'{2,}", "", text)).strip()
    if (not has_cjk(text) or len(text) > 100 or detect_english_leak(text)
            or re.search(r"[{}\[\]|ぁ-ヿ<]|待补|待填写|待核|未完成|暂无|示例|占位", text)):
        return ""
    return text


def _priority(value: str) -> dict:
    # “≥”与“可选升级”等说明保留在原文里。不将明确写着“不升级”的天赋排到末位。
    text = _text(value).replace("＝", "=").replace("＞", ">")
    if not re.search(_SKILL, text):
        return {}
    match = re.match(rf"({_SKILL}(?:\s*(?:>=|>+|≥|=)\s*{_SKILL})*)\s*(?:[。，,；;（(]|$)", text)
    groups: list[list[str]] = []
    if match:
        groups = [re.split(r"\s*=\s*", g) for g in re.split(r"\s*(?:>=|>+|≥)\s*", match[1])]
        slots = [slot for group in groups for slot in group]
        if len(set(slots)) != len(slots):
            return {}
    return {"priority_text": text, "priority": groups}


def _wiki_title(name: str) -> str:
    traveler = _TRAVELER.fullmatch(name)
    if traveler:
        return f"旅行者/{traveler[1]}/攻略"
    return f"{name}/攻略" if _ITEM.fullmatch(name) and not name.startswith("旅行者") else ""


def _wiki_icon(html: str, name: str) -> str:
    item = re.escape(name)
    match = re.search(rf'<a href="/ys/{quote(name)}" title="{item}">\s*<img alt="{item}" '
                      r'src="https://patchwiki\.biligame\.com/images/ys/[^>]*>', html)
    if not match:
        return ""
    candidates = []
    for url in re.findall(r'https://patchwiki\.biligame\.com/images/ys/[^\s",]+', match[0]):
        filename = unquote(url.rsplit("/", 1)[-1])
        size = re.fullmatch(rf"(\d+)px-{item}(?:生之花)?\.(?:png|jpe?g|webp)", filename, re.I)
        if size and int(size[1]) <= 200:
            candidates.append((int(size[1]), unescape(url)))
    return max(candidates, default=(0, ""))[1]


def _rotation_teams(entry: CatalogEntry, names: set[str], text: str, role: str) -> list[dict]:
    """配装表可能有多名候补。只认同一定位小节中逐人明确上场的四步流程。"""
    position = genshin_build_position(role)
    if not position:
        return []
    teams, seen = [], set()
    parts = re.split(r"^===作为(主[Cc]|副[Cc]|辅助)角色(?:时)?===\s*$", text, flags=re.M)
    for title, body in zip(parts[1::2], parts[2::2]):
        if genshin_build_position(title) != position:
            continue
        body = re.split(r"^==|^\{\{切换板\|折叠内容", body, maxsplit=1, flags=re.M)[0]
        for example in re.split(r"^\*<b>【流程示例】</b>[ \t]*\n", body, flags=re.M)[1:]:
            steps = re.split(r"^(?!:)", example, maxsplit=1, flags=re.M)[0].splitlines()
            lineup = []
            for i, step in enumerate(steps, 1):
                match = re.match(r":([1-4])\.\s*\{\{图标/攻略\|([^|}]+)}}上场[，。]", step)
                if not match or match[1] != str(i) or match[2] not in names:
                    break
                lineup.append(match[2])
            roster = frozenset(lineup)
            if (len(steps) == 4 and len({character_slot("genshin", n) for n in lineup}) == 4
                    and entry.name in roster and roster not in seen):
                teams.append({"members": [{"name": n} for n in lineup], "tag": f"{entry.name} · {position}"})
                seen.add(roster)
    return teams[:4]


def _wiki_teams(entry: CatalogEntry, catalog: list[CatalogEntry], text: str, *, role: str = "") -> list[dict]:
    # 很多表格列出同一位置的多名替补。只收明确说明的配装示例，且四行各有且仅有一名角色。
    names = {c.name for c in catalog if c.is_preview is False}
    if rotations := _rotation_teams(entry, names, text, role):
        return rotations
    teams, seen = [], set()
    pattern = (r"下面将围绕[^\n]*进行具体分析[^\n]*\n[^\n]*【配装示例】[^\n]*\n"
               r"\s*(?:<center>\s*)?\{\|[^\n]*\bTeamGuide\b[^\n]*\n(.*?)^\|}")
    for table in re.findall(pattern, text, flags=re.S | re.M):
        header, *rows = re.split(r"^\|-[^\n]*\n", table, flags=re.M)
        if not re.match(r"!\s*角色\s*\n", header) or len(rows) != 4:
            continue
        lineup = []
        for row in rows:
            cell = re.match(r"\|[ \t]*\{\{图标/攻略\|角色\|([^|}\n]+)}}[ \t]*\n", row)
            if cell and cell[1] in names:
                lineup.append(cell[1])
        roster = frozenset(lineup)
        if len({character_slot("genshin", n) for n in roster}) == 4 and entry.name in roster and roster not in seen:
            teams.append({"members": [{"name": member} for member in lineup]})
            seen.add(roster)
    return teams[:4]


def _wiki_text(entry: CatalogEntry, payload: dict) -> str:
    page = payload.get("parse") or {}
    title = _wiki_title(entry.name)
    if not title or page.get("title") != title or not page.get("pageid"):
        return ""
    text = re.sub(r"<!--.*?-->", "", page["wikitext"]["*"], flags=re.S).replace("\r\n", "\n")
    if _TRAVELER.fullmatch(entry.name):
        text = traveler_guide.guide_body(entry, title, text)
    if not re.match(r"^\s*\{\{角色攻略头[|}]", text) or re.search(r"\{\{\s*(?:施工中|未完成)\s*[|}]", text):
        return ""
    return text


def _wiki_guide(entry: CatalogEntry, catalog: list[CatalogEntry], payload: dict) -> dict:
    if not (text := _wiki_text(entry, payload)):
        return {}
    title = _wiki_title(entry.name)
    html = payload["parse"]["text"]["*"]
    # 折叠内容可能是完全不同的玩法，不能用它来填默认流派的缺项。
    default = text.split("{{角色/配装推荐|折叠内容}}", 1)[0]
    build = re.search(r"\{\{简易配装\s*\n(.*?)^\s*}}", default, flags=re.S | re.M)
    if not build:
        return {}
    block = build[1]
    if _TRAVELER.fullmatch(entry.name):
        # 同一加点字段可能分行标注站场、速切爆发两种条件，不能只留第一行。
        block = re.sub(r"(^[ \t]*\|技能升级推荐[ \t]*=[^\n]*)<br\s*/?>[ \t]*\n[ \t]*(?=[^|\s])",
                       r"\1　", block, flags=re.M | re.I)
    rows = re.findall(r"^[ \t]*\|([^|=\n]+?)[ \t]*=[ \t]*([^\n]*)", block, flags=re.M)
    fields = dict(rows)
    if len(fields) != len(rows):
        return {}
    roles = re.findall(r"\{\{角色/配装推荐\|默认显示\|([^}]+)}}", default[:build.start()])
    role = _text(roles[0]) if roles else ""
    if _TRAVELER.fullmatch(entry.name) and (not role or len(roles) != 1
                                           or "折叠内容" in default[:build.start()]
                                           or "角色/配装推荐|内容结束" in default[:build.start()]):
        return {}
    guide = {"source": "原神 BWIKI", "url": _WIKI + quote(title), "role": role,
             **_priority(fields.get("技能升级推荐", ""))}
    weapons, sets = [], []
    for key, value in rows:
        if re.fullmatch(r"(毕业|可选)武器[123]?", key):
            for name in re.findall(r"\{\{图标\|武器\|([^|}]+)(?:\|[^{}]*)?}}", value):
                if _ITEM.fullmatch(name) and not any(w["name"] == name for w in weapons):
                    weapons.append({"name": name, "icon_url": _wiki_icon(html, name), "note": key[:2] + "武器"})
        elif re.fullmatch("圣遗物[123]", key):
            pieces = re.findall(r"\{\{图标\|圣遗物\|([^|}]+)\|[^{}]*?([24])件套}}", value)
            if not pieces or not all(_ITEM.fullmatch(n) for n, _ in pieces):
                continue
            if len(pieces) == 1 and pieces[0][1] == "4":
                name = pieces[0][0]
                item = {"name": name, "icon_url": _wiki_icon(html, name), "pieces": 4}
            elif len(pieces) == 2 and all(n == "2" for _, n in pieces) and pieces[0][0] != pieces[1][0]:
                item = {"name": " + ".join(f"{name} ×2" for name, _ in pieces)}
            else:
                continue
            # 保留来源明示的适用条件，例如需要特定队友的套装。
            label = re.match(r"^([\u4e00-\u9fff·]{1,12})[:：]", _text(fields.get("圣遗物描述" + key[-1], "")))
            if label:
                item["kind"] = label[1]
            sets.append(item)
    if not weapons and not sets:
        return {}
    guide.update(weapons=weapons, sets=sets, main_stats=[
        {"slot": label, "stat": stat} for key, label in _SLOTS.items() if (stat := _text(fields.get(key, "")))
    ])
    if sub := _text(fields.get("副词条", "")):
        guide["sub_stats"] = [sub]
    # 旅行者攻略可能同时包含站场和辅助玩法，未注明流派的配装表无法确认队内定位。
    examples = (traveler_guide.same_role_teams(entry, catalog, text, role) if _TRAVELER.fullmatch(entry.name)
                else _wiki_teams(entry, catalog, text, role=role))
    if examples:
        guide.update(teams=examples, team_url=guide["url"], team_source=guide["source"])
    return guide


def _obc_icons(cell: str) -> list[dict]:
    items = []
    for tag in re.findall(r'<span [^>]*\bdata-entry-id="[^"]+"[^>]*>', cell):
        attrs = dict(re.findall(r'data-entry-([a-z]+)="([^"]*)"', tag))
        name, eid = attrs.get("name", ""), attrs["id"]
        if (attrs.get("status") != "Online" or not eid.isdigit() or not _ITEM.fullmatch(name)
                or attrs.get("link", "").split("?")[0] != f"/ys/obc/content/{eid}/detail"):
            continue
        icon = attrs.get("img", "")
        if not re.match(r"https://(?:uploadstatic|act-upload)\.mihoyo\.com/", icon):
            icon = ""
        items.append({"name": name, "icon_url": icon, "entry_id": eid})
    return items


def _obc_equipment_tables(page: dict, suffix: str) -> list[dict]:
    tables = []
    for module in page.get("modules", []):
        if module.get("name") != "推荐装备" or module.get("is_hidden"):
            continue
        for component in module.get("components", []):
            tables.extend(json.loads(component["data"]).get("tables", []))
    if not suffix:
        return tables
    # 旅行者某类装备已按元素分栏时，只用唯一的本元素表，不依赖组件或页签顺序。
    selected = []
    for label in ("武器推荐", "圣遗物推荐"):
        split = any(str(t.get("tab_name") or "").startswith(label + "（") for t in tables)
        tab = label + suffix if split else label
        matches = [t for t in tables if t.get("tab_name") == tab]
        if len(matches) == 1:
            selected.append({**matches[0], "tab_name": label})
    return selected


def _obc_guide(entry: CatalogEntry, page: dict) -> dict:
    """单源故障时保留官方推荐。圣遗物与词条仅采用同一行，不拼接不同玩法。"""
    if (str(page.get("id")) != entry.entry_id or page.get("name") != entry.name.split("（")[0]
            or page.get("status") != "Online" or page.get("beta")):
        return {}
    suffix = ""
    if entry.name.startswith("旅行者"):
        if not traveler_guide.verified_form(entry) or not valid_wiki("genshin", entry, page):
            return {}
        suffix = f"（{entry.element}元素）"
    guide: dict[str, Any] = {"source": "米游社·观测枢", "url": _OBC + entry.entry_id + "/detail"}
    for table in _obc_equipment_tables(page, suffix):
        if table.get("tab_name") == "武器推荐":
            guide["weapons"] = [w for row in table["row"] if row for w in _obc_icons(row[0])][:6]
        if table.get("tab_name") != "圣遗物推荐" or "sets" in guide:
            continue
        for cell, description in table["row"]:
            items = _obc_icons(cell)
            if len(items) != 1:
                continue
            guide["sets"] = items
            stats = clean_html_text(description)
            if re.search("[4四]件套", stats):
                items[0]["pieces"] = 4
            guide["main_stats"] = [
                {"slot": label, "stat": stat} for label, raw in
                re.findall(r"^(时之沙|空之杯|理之冠)[:：](.+)$", stats, flags=re.M)
                if (stat := _text(raw))
            ]
            if sub := re.search(r"^副词条[:：](.+)$", stats, flags=re.M):
                if line := _text(sub[1]):
                    guide["sub_stats"] = [line]
            break
    return guide if guide.get("weapons") or guide.get("sets") else {}


@lru_cache(maxsize=1)
def _english_names() -> dict[str, str]:
    aliases = AliasResolver(Path(__file__).with_name("aliases.json"))
    return {name: alias for alias, name in aliases.exact.items() if re.fullmatch("[a-zA-Z ]+", alias)}


def _builds_identity(entry: CatalogEntry) -> tuple[str, str]:
    known = _english_names().get(entry.name, "")
    en_name = entry.raw.get("en_name") or known
    if not isinstance(en_name, str) or (known and known.lower() != en_name.lower()):
        return "", ""
    if traveler := _TRAVELER.fullmatch(entry.name):
        element = _ELEMENTS[traveler[1]]
        sex = "boy" if traveler[2] == "男" else "girl"
        if en_name.lower() != f"{element} traveler {sex}":
            return "", ""
        return "traveler_" + element, f"旅行者 ({traveler[1]})"
    if not re.fullmatch(r"[a-zA-Z]+(?: [a-zA-Z]+)*", en_name):
        return "", ""
    return en_name.lower().replace(" ", "_"), entry.name


def _team_member(body: str) -> tuple[str, str, str, str] | None:
    """角色名、站位、元素和示例命座必须来自同一名队员的链接。"""
    labels = re.findall(r"<p>\s*<small>([^<>]+)</small>\s*<span>([^<>]+)</span>"
                        r"\s*(?:<small>([^<>]+)</small>)?\s*</p>", body)
    if len(labels) != 1:
        return None
    role, name, element = (value.strip() for value in labels[0])
    if role not in GENSHIN_TEAM_ROLES:
        return None
    badges = re.findall(r"<b>(.*?)</b>", body, flags=re.S)
    rank = ""
    if badges:
        if len(badges) != 1:
            return None
        badge = re.fullmatch(r"C\s*([0-6])", re.sub(r"<!--\s*-->", "", badges[0]).strip())
        if not badge:
            return None
        rank = badge[1]
    return name, GENSHIN_TEAM_ROLES[role], element.lower(), rank


def _teams(entry: CatalogEntry, catalog: list[CatalogEntry], html: str, *, build_role: str = "",
           example_lead: str = "") -> list[dict]:
    slug, name = _builds_identity(entry)
    breadcrumbs = []
    for script in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, flags=re.S):
        obj = json.loads(script)
        if isinstance(obj, dict) and obj.get("@type") == "BreadcrumbList":
            breadcrumbs.append(obj["itemListElement"][-1])
    if (len(breadcrumbs) != 1 or breadcrumbs[0].get("name") != name
            or breadcrumbs[0].get("item") != _BUILDS + slug):
        return []
    position = genshin_build_position(build_role)
    members = {}
    for char in catalog:
        if char.is_preview is not False:
            continue
        identity = _builds_identity(entry if entry.name == char.name else char)
        if not identity[0]:
            continue
        # 站点只注明旅行者元素。本人沿用已核实的具体形态，队友按元素留待角色库确认。
        if traveler := _TRAVELER.fullmatch(char.name):
            if not _TRAVELER.fullmatch(entry.name):
                members[identity] = ("旅行者·" + traveler[1], _ELEMENTS[traveler[1]])
            elif char.name == entry.name:
                members[identity] = (char.name, _ELEMENTS[traveler[1]])
        else:
            members[identity] = (char.name, _ELEMENTS.get(char.element, ""))
    section = re.search(r'<section id="teams"[^>]*>(.*?)</section>', html, flags=re.S)
    teams, seen = [], set()
    for article in re.findall(r"<article\b[^>]*>(.*?)</article>", section[1] if section else "", flags=re.S):
        head, separator, block = article.partition('<div class="guide-members">')
        if not separator:
            continue
        if build_role == "冻结挂水":
            titles = re.findall(r"<h3\b[^>]*>([^<>]+)</h3>", head)
            if len(titles) != 1 or not re.search("冻结|永冻", titles[0]):
                continue
        links = re.findall(r'<a href="/cn/character/([a-z0-9_]+)">(.*?)</a>', block, flags=re.S)
        if len(links) != 4:
            continue
        names, ranks, elements = [], [], set()
        target_role = ""
        for key, body in links:
            parsed = _team_member(body)
            if not parsed:
                break
            label, role, element, rank = parsed
            member, expected = members.get((key, label), ("", ""))
            if not member or (element and expected and element != expected):
                break
            if example_lead and (not element or not expected or (role == "主输出") != (member == example_lead)):
                break
            names.append(member)
            elements.add(expected)
            if member == entry.name:
                target_role = role
            if rank:
                ranks.append(f"{member} {rank} 命")
        # 先筛选同流派示例再限量，不能拿站场队去填后台配装的空位。
        if len(names) != 4 or not target_role or (position and target_role != position):
            continue
        if build_role == "冻结挂水" and (entry.element != "水" or "cryo" not in elements):
            continue
        roster = frozenset(names)
        if (len({character_slot("genshin", n) for n in roster}) == 4 and entry.name in roster
                and (example_lead in roster if example_lead else roster not in seen)):
            teams.append({"members": [{"name": member} for member in names], "tag": f"{entry.name} · {target_role}",
                          "note": "示例命座　" + "、".join(ranks) if ranks else ""})
            if build_role == "冻结挂水":
                teams[-1]["theme"] = "冻结"
            seen.add(roster)
    # 补充命座前还要核对整队及重复记录，不以页面列表顺序选取命座。
    return teams if example_lead else teams[:4]


def _wiki_payload(title: str, proxy: str | None) -> dict:
    return _get(f"{_WIKI}api.php?action=parse&page={quote(title)}&prop=wikitext%7Ctext&format=json",
                proxy, wiki=True)


def _support_examples(entry: CatalogEntry, catalog: list[CatalogEntry], guide: dict, page: dict,
                      proxy: str | None) -> str:
    """冰主辅助流派只认同站明确引用的星扩散队。额外读取至多一个已开放角色的攻略。"""
    lead = traveler_guide.support_lead(catalog, page["text"]["*"])
    if not lead or not (title := _wiki_title(lead.name)):
        return ""
    payload = _wiki_payload(title, proxy)
    if payload.get("parse", {}).get("pageid") == page["pageid"]:
        return ""
    teams = traveler_guide.support_teams(entry, catalog, lead, _wiki_text(lead, payload))
    if not teams:
        return ""
    guide.update(teams=teams, team_url=_WIKI + quote(title), team_source=guide["source"])
    guide["sources"] = [
        {"name": guide["source"], "url": guide["url"],
         "fields": ["配装", "加点"] if guide.get("priority_text") else ["配装"]},
        {"name": guide["source"], "url": guide["team_url"], "fields": ["配队"]},
    ]
    return lead.name


def _example_ranks(guide: dict, examples: list[dict], url: str) -> None:
    """队伍和定位已经由 BWIKI 的辅助栏目与上场流程确认，另一站只补同一阵容的示例命座。"""
    def roster(team):
        return frozenset(m["name"] for m in team["members"])

    for team in guide["teams"]:
        notes = {t["note"] for t in examples if roster(t) == roster(team)}
        if len(notes) == 1 and (note := notes.pop()):
            team["note"] = note
    if any(t.get("note") for t in guide["teams"]):
        guide["sources"].append({"name": "Genshin-Builds", "url": url, "fields": ["示例命座"]})


def fetch_guide(
    entry: CatalogEntry, catalog: list[CatalogEntry], *, cache_dir: Path, proxy: str | None = None,
    page: dict | None = None,
) -> dict:
    """同一角色各来源独立降级。装备、升级顺序缺项时不据其他流派或栏目排序推断。"""
    is_traveler = entry.name.startswith("旅行者")
    if is_traveler and not traveler_guide.verified_form(entry):
        return {}
    if entry.is_preview is not False or not any(
        c.entry_id == entry.entry_id and c.name == entry.name and c.is_preview is False
        and (not is_traveler or traveler_guide.verified_form(c)) for c in catalog
    ):
        return {}
    guide = {}
    if title := _wiki_title(entry.name):
        try:
            payload = _wiki_payload(title, proxy)
            guide = _wiki_guide(entry, catalog, payload)
        except Exception as exc:
            print(f"[WARN] {entry.name} 的 BWIKI 攻略不可用：{exc}")
    if not guide and page:
        try:
            guide = _obc_guide(entry, page)
        except (AttributeError, KeyError, TypeError, ValueError):
            print(f"[WARN] {entry.name} 的观测枢推荐装备格式异常")
    if guide.get("weapons"):
        index = _weapon_index(cache_dir, proxy)
        verified = []
        for weapon in guide["weapons"]:
            row = index.get(weapon["name"])
            if isinstance(row, dict):
                if ((entry.raw.get("weapon_type") and row.get("type") != entry.raw["weapon_type"])
                        or (weapon.get("entry_id") and weapon["entry_id"] != row.get("id"))):
                    continue
                if type(row.get("rarity")) is int and 1 <= row["rarity"] <= 5:
                    weapon["rarity"] = row["rarity"]
                if re.match(r"https://(?:uploadstatic|act-upload)\.mihoyo\.com/", str(row.get("icon"))):
                    weapon["icon_url"] = row["icon"]
            verified.append(weapon)
        guide["weapons"] = verified
    lead = ""
    if is_traveler:
        if not genshin_build_position(guide.get("role") or ""):
            return guide
        if entry.element == "冰" and guide["role"] == "星烁辅助":
            try:
                lead = _support_examples(entry, catalog, guide, payload["parse"], proxy)
            except Exception as exc:
                print(f"[WARN] {entry.name} 的星扩散队参考不可用：{exc}")
            if not lead:
                return guide
    slug, _ = _builds_identity(entry)
    if slug:
        url = _BUILDS + slug
        try:
            html = _get(url, proxy, html=True)
            if lead:
                _example_ranks(guide, _teams(entry, catalog, html, example_lead=lead), url)
            elif teams := _teams(entry, catalog, html, build_role=guide.get("role") or ""):
                guide.update(teams=teams, team_url=url, team_source="Genshin-Builds")
                if not guide.get("source"):
                    guide.update(source="Genshin-Builds", url=url)
        except Exception as exc:
            print(f"[WARN] {entry.name} 的配队参考不可用：{exc}")
    return guide

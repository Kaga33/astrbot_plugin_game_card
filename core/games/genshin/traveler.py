"""旅行者的同元素攻略和冰主辅助队。引用页只用于确认本队的出场流程。"""
from __future__ import annotations

import re
from urllib.parse import unquote

from ...models import CatalogEntry
from ...quality import character_slot
from ..hoyo_catalog import form_mismatch

TRAVELER = re.compile(r"旅行者·([风岩雷草水火冰])（([男女])）")


def verified_form(entry: CatalogEntry) -> bool:
    aid, kind = entry.raw.get("avatar_id"), entry.raw.get("weapon_type")
    if (entry.is_preview is not False or not TRAVELER.fullmatch(entry.name)
            or not all((entry.entry_id, entry.element, aid, kind))):
        return False
    return not form_mismatch("genshin", entry.name, aid, entry.element, kind, entry.entry_id)


def _skills_match(entry: CatalogEntry, text: str) -> bool:
    for slot in ("元素战技", "元素爆发"):
        names = [s.get("name") for s in entry.raw.get("skill_list") or [] if s.get("pos_name") == slot]
        if len(names) != 1 or not names[0] or names[0] not in text:
            return False
    return True


def guide_body(entry: CatalogEntry, title: str, text: str) -> str:
    """只接受明确包含本形态的页首导航。形态仍须与国服目录的技能相符。"""
    if not verified_form(entry):
        return ""
    nav = re.match(r"\s*\{\{多义词\|当前项=\{\{PAGENAME}}\|多义词="
                   r"(旅行者/攻略(?:、旅行者/[风岩雷草水火冰]/攻略)+)}}[ \t]*\n", text)
    if nav:
        links = nav[1].split("、")
        if title not in links or len(set(links)) != len(links):
            return ""
        text = text[nav.end():]
    return text if _skills_match(entry, text) else ""


def support_lead(catalog: list[CatalogEntry], html: str) -> CatalogEntry | None:
    """仅从冰主的辅助小节取一个已开放的星扩散队站场角色，不直接请求页面给出的地址。"""
    parts = html.split('id="作为辅助角色">作为辅助角色</span>')
    if len(parts) != 2:
        return None
    section = re.split(r"<h[1-3]\b", parts[1], maxsplit=1)[0]
    for box in section.split('<div class="team-box">')[1:]:
        if '<div class="team-name">星扩散队</div>' not in box:
            continue
        links = re.findall(r'<a href="([^"]+)" title="([^"]+)">([^<>]+)</a>', box)
        if len(links) != 1:
            continue
        href, title, name = links[0]
        if title != name + "/攻略" or unquote(href) != f"/ys/{title}#阵容搭配":
            continue
        leads = [c for c in catalog if c.name == name and c.is_preview is False and c.element == "风"]
        if len(leads) == 1 and not name.startswith("旅行者"):
            return leads[0]
    return None


def _team_body(text: str, role: str) -> tuple[str, set[str]]:
    """只看阵容搭配的默认页，页签和队伍类型必须同时匹配。"""
    parts = re.split(r"^==阵容搭配==\s*$", text, flags=re.M)
    if len(parts) != 2:
        return "", set()
    section = re.split(r"^==", parts[1], maxsplit=1, flags=re.M)[0]
    head, _, body = section.partition("{{切换板|显示内容}}")
    body, end, _ = body.partition("{{切换板|内容结束}}")
    team = re.match(r"\s*\{\{角色/阵容搭配\|配队\s*\|队伍类型=([^\n|{}]+)\s*\|辅助角色=([^\n|{}]+)\s*}}", body)
    if (not team or team[1] != role or not end or "{{切换板|" in body
            or re.findall(r"\{\{切换板\|默认显示\|([^}]+)}}", head) != [role]
            or body.count("{{角色/阵容搭配|配队") != 1):
        return "", set()
    return body, set(team[2].split("、"))


def same_role_teams(entry: CatalogEntry, catalog: list[CatalogEntry], text: str, role: str) -> list[dict]:
    """水主等同页示例允许同一队员多次行动。表格、流程和每人的技能都须吻合。"""
    body, candidates = _team_body(text, role)
    tables = re.findall(r"^\{\|[^\n]*\bTeamGuide\b[^\n]*\n(.*?)^\|}", body, flags=re.M | re.S)
    actions = re.split(r"^'''参考技能顺序'''[：:][ \t]*\n", body, flags=re.M)
    if len(tables) != 1 or len(actions) != 2:
        return []
    header, *rows = re.split(r"^\|-[^\n]*\n", tables[0], flags=re.M)
    if not re.match(r"!\s*角色\s*\n", header) or len(rows) != 4:
        return []
    form = "旅行者/" + entry.element
    roster = {}
    for row in rows:
        cell = re.match(r"\|[ \t]*\{\{图标/攻略\|角色\|([^|}\n]+)}}[ \t]*\n", row)
        if not cell:
            return []
        name = form if cell[1] == "旅行者" else cell[1]
        if name != form and name not in candidates:
            return []
        matches = [entry] if name == form else [c for c in catalog if c.name == name and c.is_preview is False]
        if len(matches) != 1:
            return []
        roster[name] = matches[0]
    if form not in roster or len({character_slot("genshin", c.name) for c in roster.values()}) != 4:
        return []
    # 表格只写「旅行者」时，必须由下方实际施放的技能和带元素的图标明确形态。
    used = {name: [] for name in roster}
    for i, line in enumerate(actions[1].strip().splitlines(), 1):
        match = re.match(r":(\d+)\.\s*(?:[\u4e00-\u9fff]{1,5}形态)?\{\{图标/攻略\|([^|}]+)}}(?:上场)?施放", line)
        if not match or match[1] != str(i) or match[2] not in roster or line.count("{{图标/攻略|") != 1:
            return []
        used[match[2]].append(line)
    if not all(_skills_match(c, "".join(used[n])) for n, c in roster.items()):
        return []
    return [{"members": [{"name": c.name} for c in roster.values()], "tag": f"{entry.name} · {role}"}]


def support_teams(entry: CatalogEntry, catalog: list[CatalogEntry], lead: CatalogEntry, text: str) -> list[dict]:
    """只取参照页同一星扩散队的四步上场流程。允许一个步骤明确列出 a / b 两个选项。"""
    body, candidates = _team_body(text, "星扩散队")
    if "旅行者/冰" not in candidates:
        return []
    examples = re.split(r"^\*<b>【流程示例】</b>[ \t]*\n", body, flags=re.M)
    if len(examples) != 2:
        return []
    lines = re.split(r"^(?!:)", examples[1], maxsplit=1, flags=re.M)[0].splitlines()
    names = {c.name for c in catalog if c.is_preview is False and not c.name.startswith("旅行者")
             and (c.name == lead.name or c.name in candidates)}
    steps = {}
    for line in lines:
        match = re.match(r":([1-4][ab]?)\.\s*\{\{图标/攻略\|([^|}]+)}}上场[，。]", line)
        # 效果说明可提及队友，同一步有第二人上场时不能只保留第一个人。
        if (not match or match[1] in steps
                or re.search(r"\{\{图标/攻略\|[^{}]+}}\s*上场", line[match.end():])):
            return []
        member = match[2]
        if member == "旅行者/冰" and _skills_match(entry, line):
            member = entry.name
        elif member not in names or (member == lead.name and not _skills_match(lead, line)):
            return []
        steps[match[1]] = member
    expected = list("1234")
    split = next((k for k in expected if k + "a" in steps), None)
    if split:
        i = expected.index(split)
        expected[i:i + 1] = [split + "a", split + "b"]
    if list(steps) != expected or len(set(steps.values())) != len(steps):
        return []
    result = []
    for option in ("a", "b") if split else ("",):
        lineup = [steps[k + option if k == split else k] for k in "1234"]
        if (entry.name in lineup and lead.name in lineup
                and len({character_slot("genshin", n) for n in lineup}) == 4):
            result.append({"members": [{"name": n} for n in lineup], "tag": f"{entry.name} · 辅助"})
    return result

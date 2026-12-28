"""终末地中文资料补全。阶段二按精确角色 ID 读取 CEP，档案缺失时再查中文人事简述。"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from html import unescape
from http.client import HTTPException
from pathlib import Path
from typing import Any

from ...dict_cache import is_retryable_http_error, load_cached_dict, save_cached_dict
from ...material_steps import END_SKILLS, Steps
from ...quality import has_cjk
from .sources import _extract_rsc_payload_text, clean_html_text, http_get_text, profile_text

CEP_HOST = "https://end.canmoe.com"
CEP_INDEX = f"{CEP_HOST}/zh-CN/wiki/characters"
_OPERATOR_ID = r"chr_\d{4}_[a-z0-9_]+"
_SLOTS = {"普通攻击": "Basic Attack", "战技": "Battle Skill", "连携技": "Combo Skill", "终结技": "Ultimate"}
_SKILL_IDS = set(END_SKILLS)
_ENDMIN_VARIANTS = {"female": "chr_0003_endminf", "male": "chr_0002_endminm"}


def _fetch(
    url: str, parse: Callable[[str], dict[str, Any]], cache: Path, proxy: str | None,
) -> dict[str, Any]:
    """每种来源独立回退，空页、错页或解析失败不得替换已校验缓存。"""
    for attempt in range(2):
        try:
            result = parse(http_get_text(url, proxy=proxy, timeout=7))
            if not result:
                raise ValueError("无匹配资料")
        except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError) as exc:
            if not attempt and (is_retryable_http_error(exc) or isinstance(exc, ValueError)):
                time.sleep(1.5)
                continue
            print(f"[WARN] 终末地补充来源不可用，尝试缓存 {url}: {exc}")
            return load_cached_dict(cache) or {}
        try:
            save_cached_dict(cache, result)
        except OSError as exc:
            print(f"[WARN] 终末地补充资料缓存写入失败: {exc}")
        return result
    return {}


def parse_cep_index(page: str) -> dict[str, str]:
    """仅信任简中站干员目录的 JSON-LD，重名不猜测。"""
    index: dict[str, set[str]] = {}
    for payload in re.findall(r'<script\b[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            root = json.loads(payload)
        except ValueError:
            continue
        for _, node in _records(root):
            entity = node.get("mainEntity")
            if not isinstance(entity, dict) or not isinstance(entity.get("itemListElement"), list):
                continue
            for item in entity["itemListElement"]:
                if not isinstance(item, dict):
                    continue
                match = re.fullmatch(re.escape(CEP_INDEX) + f"/({_OPERATOR_ID})", str(item.get("url") or ""))
                name = str(item.get("name") or "").strip()
                if match and has_cjk(name):
                    index.setdefault(name, set()).add(match[1])
    return {name: next(iter(ids)) for name, ids in index.items() if len(ids) == 1}


def fetch_cep_index(cache_dir: Path, proxy: str | None) -> dict[str, str]:
    return _fetch(CEP_INDEX, parse_cep_index, cache_dir / "cep_index.json", proxy)


def _section(page: str, section: str) -> str:
    match = re.search(rf'<section\b[^>]*\bid="{section}"[^>]*>(.*?)</section>', page, re.S)
    return match[1] if match else ""


def _articles(section: str) -> list[str]:
    return re.findall(r"<article\b[^>]*>(.*?)</article>", section, re.S)


def _image(section: str, prefix: str, *, stem: str = "") -> str:
    filename = re.escape(stem) if stem else r"[\w-]+"
    match = re.search(rf'<img\b[^>]*\bsrc="(/images/{prefix}{filename}\.avif(?:\?v=[\da-f]+)?)"', section)
    return CEP_HOST + match[1] if match else ""


def _text(markup: str) -> str:
    return unescape(re.sub(r"<[^>]+>", "", markup)).strip()


def _total(rows: list, names: dict[str, str]) -> dict[str, int]:
    """缺任一材料名、数量或升阶记录，整组不展示合计，避免把部分量当总量。"""
    amounts: Counter[str] = Counter()
    for row in rows:
        if not isinstance(row, list) or not row:
            return {}
        for pair in row:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                return {}
            code, count = pair
            if not isinstance(code, str) or not names.get(code) or type(count) is not int or count <= 0:
                return {}
            amounts[names[code]] += count
    return dict(amounts)


def _records(node: Any, article: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    """遍历 React 组件属性并保留上级 article 的 key 作为突破阶段标识。"""
    if isinstance(node, dict):
        yield article, node
        for child in node.values():
            yield from _records(child, article)
    elif isinstance(node, list):
        if len(node) >= 3 and node[:2] == ["$", "article"]:
            article = str(node[2])
        for child in node:
            yield from _records(child, article)


def _materials(
    page: str, operator_id: str, icons: dict[str, str], rarities: dict[str, int],
) -> tuple[dict[str, dict[str, int]], dict[str, Steps]]:
    """从同一页读取物品字典、突破和技能逐级原始数值，排除天赋消耗和 1.6k 等简写。"""
    names: dict[str, str] = {}
    promotions: dict[str, list] = {}
    skills: dict[str, dict[str, list]] = {}
    for line in _extract_rsc_payload_text(page).splitlines():
        if not any(key in line for key in ('"catalog"', '"skillId"', 'item_char_break_stage_')):
            continue
        try:
            root = json.loads(line.partition(":")[2])
        except ValueError:
            continue
        for stage, record in _records(root):
            for code, item in (record.get("catalog") or {}).items():
                label, icon = item.get("name", ""), item.get("iconId", "")
                if not has_cjk(label) or not re.fullmatch(r"item_[a-z0-9_]+", icon):
                    continue
                names[code] = label
                icons[label] = f"{CEP_HOST}/images/items/{icon}.avif"
                if type(item.get("rarity")) is int and 1 <= item["rarity"] <= 6:
                    rarities[label] = item["rarity"]
            row = record.get("materials")
            if (stage in {"1", "2", "3", "4"} and isinstance(row, list)
                    and any(isinstance(v, dict) and str(v.get("itemId")).startswith("item_char_break_stage_")
                            for v in row)):
                valid = stage not in promotions and all(isinstance(v, dict) for v in row)
                promotions[stage] = [(v.get("itemId"), v.get("count")) for v in row] if valid else []
            skill = record.get("skillId", "")
            if not skill.startswith(operator_id + "_"):
                continue
            slot = skill[len(operator_id) + 1:]
            if slot not in _SKILL_IDS:
                continue
            levels = record.get("levels") or {}
            labels, costs = levels.get("labels", []), levels.get("materials", [])
            if slot in skills or len(labels) != len(costs) or len(labels) != len(set(labels)):
                skills[slot] = {}
            else:
                skills[slot] = dict(zip(labels, costs))
    result: dict[str, dict[str, int]] = {}
    steps: dict[str, Steps] = {}
    if len(promotions) == 4:
        stages = [promotions[str(i)] for i in range(1, 5)]
        result["elite_materials"] = _total(stages, names)
        if result["elite_materials"]:
            steps["elite_materials"] = {"精英化": [_total([row], names) for row in stages]}
    if skills.keys() == _SKILL_IDS:
        for key, labels in (
            ("skill_materials", [f"Lv.{n}" for n in range(2, 10)]),
            ("mastery_materials", ["M1", "M2", "M3"]),
        ):
            rows = [group.get(label, []) for group in skills.values() for label in labels]
            result[key] = _total(rows, names)
            if result[key]:
                steps[key] = {
                    END_SKILLS[slot]: [_total([group[label]], names) for label in labels]
                    for slot, group in skills.items()
                }
    return result, steps


def parse_cep_profile(page: str, name: str, operator_id: str) -> dict[str, Any]:
    """同时核验页标题和立绘所属 ID，按技能类别与潜能阶数对齐，避免按出现顺序误配。"""
    overview = _section(page, "overview")
    title = re.search(r"<h2\b[^>]*>(.*?)</h2>", overview, re.S)
    portrait = _image(overview, "characters/full/")
    if not title or _text(title[1]) != name:
        return {}
    # 管理员共用一个目录 ID，立绘以性别后缀区分，潜能插图使用不同的形象 ID。
    endmin = (name, operator_id) == ("管理员", "chr_9000_endmin")
    art_ids = {operator_id: operator_id}
    if endmin:
        art_ids.update({f"{operator_id}-{key}": value for key, value in _ENDMIN_VARIANTS.items()})
    art_id = next((value for key, value in art_ids.items()
                   if portrait.split("?")[0] == f"{CEP_HOST}/images/characters/full/{key}.avif"), "")
    if not art_id:
        return {}
    fields = {_text(k): _text(v) for k, v in re.findall(r"<dt\b[^>]*>(.*?)</dt>\s*<dd\b[^>]*>(.*?)</dd>", overview, re.S)}
    rarity = re.search(r'aria-label="([456])★"', overview)
    skills, icons, item_icons, rarities = {}, {}, {}, {}
    talents, potentials = {}, {}
    tags: list[str] = []
    trigger = ""
    pending_fifth = False
    for section in ("skills", "talents", "potentials"):
        for article in _articles(_section(page, section)):
            heading = re.search(r"<h3\b[^>]*>(.*?)</h3>", article, re.S)
            badge = re.search(r'<span\b[^>]*data-slot="badge"[^>]*>(.*?)</span>', article, re.S)
            if not heading or not badge:
                continue
            label, title_text = _text(badge[1]), _text(heading[1])
            body = re.split(r'<span class="whitespace-pre-line\b[^>]*>', article, maxsplit=1)
            desc = _text(body[-1].split("</div>")[0].split("<button")[0]) if len(body) > 1 else ""
            if (endmin and section == "potentials" and re.fullmatch(r"潜能等级\s*5", label)
                    and title_text == desc == "？？？"):
                pending_fifth = True
            if not has_cjk(title_text) or not profile_text(title_text):
                continue
            if section == "skills" and label in _SLOTS:
                slot = _SLOTS[label]
                skills[slot] = title_text
                icons[slot] = _image(article, "wiki/skills/")
                if label == "连携技" and desc:
                    trigger = desc.splitlines()[0][:95]
                if label != "普通攻击":
                    tags.extend(re.findall(r"(?:自然|电磁|灼热|寒冷)附着|法术爆发|击飞|倒地|破防|碎甲|猛击|燃烧|腐蚀|导电|冻结", desc))
                    if re.search(r"恢复.{0,8}技力", desc):
                        tags.insert(0, "技力回复")
            elif section == "talents" and desc:
                talents[title_text] = {"name": title_text, "summary": desc.replace("\n", " ")}
            elif section == "potentials" and (m := re.fullmatch(r"潜能等级\s*([1-5])", label)):
                idx = int(m[1])
                image = _image(article, "wiki/character-potential/", stem=f"item_pic_{idx}_{art_id}")
                potentials[idx] = {
                    "node_num": idx, "title": title_text, "summary": desc.replace("\n", " "),
                    "image_url": image,
                }
    if not skills and not potentials:
        return {}
    materials, material_steps = _materials(page, operator_id, item_icons, rarities)
    return {
        "name": name, "operator_id": operator_id, "rarity": int(rarity[1]) if rarity else 0,
        "element": fields.get("元素", ""), "op_class": fields.get("职业", ""),
        "weapon_type": fields.get("武器类型", ""), "main_stat": fields.get("主能力", ""),
        "sub_stat": fields.get("副能力", ""), "skills_by_slot": skills, "combo_trigger": trigger,
        "tags": list(dict.fromkeys(tags)), "talents": list(talents.values()),
        "potentials": list(potentials.values()), "material_counts": materials, "material_steps": material_steps,
        **({"cep_pending_potential": 5} if pending_fifth and potentials.keys() == {1, 2, 3, 4}
           and all(profile_text(p["summary"]) for p in potentials.values()) else {}),
        "material_rarities": rarities,
        "images": {"skill_icons": icons, "item_icons": item_icons, "cep_portrait_url": portrait},
    }


def parse_personnel(page: str, name: str) -> dict[str, str]:
    """同一中文详情页中，先验证基础档案代号，再取身份认证和人事简述。"""
    result: dict[str, str] = {}
    for article in _articles(page):
        lines = clean_html_text(article).splitlines()
        if not lines:
            continue
        if lines[0] == "基础档案":
            if f"【代号】{name}" not in lines:
                return {}
            result["name"] = name
            for line in lines:
                if line.startswith("【身份认证】"):
                    result["faction"] = line.removeprefix("【身份认证】").strip()
        if lines[0] == "人事简述" and len(lines) > 1:
            result["role_comment"] = lines[1][:95]
    return result if result.get("name") == name else {}


def supplement_operator(
    name: str, bwiki: dict[str, Any], slug: str, index: dict[str, str], terms: dict[str, Any],
    cache_dir: Path, proxy: str | None,
) -> dict[str, Any]:
    """保留已验证的 BWIKI 字段，CEP 只补缺项和技能、潜能、材料图片。"""
    if bwiki.get("name") != name:
        bwiki = {}
    sources = ["BWIKI"] if bwiki else []
    profile: dict[str, Any] = {}
    cid = index.get(name, "")
    if re.fullmatch(_OPERATOR_ID, cid):
        profile = _fetch(
            f"{CEP_INDEX}/{cid}", lambda h: parse_cep_profile(h, name, cid),
            cache_dir / f"{cid}.json", proxy,
        )
        if profile.get("name") != name or profile.get("operator_id") != cid:
            profile = {}
    if profile:
        sources.append("CEP")
    result = {**profile, **{key: val for key, val in bwiki.items() if val}}
    if re.fullmatch(r"[a-z0-9-]+", slug) and (not result.get("role_comment") or not result.get("faction")):
        personnel = _fetch(
            f"https://endfield.ooo.run/zh/operators/{slug}", lambda h: parse_personnel(h, name),
            cache_dir / f"personnel_{slug}.json", proxy,
        )
        if personnel.get("name") == name:
            sources.append("基质工具箱")
            for key in ("name", "role_comment", "faction"):
                if personnel.get(key) and not result.get(key):
                    result[key] = personnel[key]
    if not result:
        return {}
    result["profile_sources"] = sources
    result["tags"] = list(dict.fromkeys([*(bwiki.get("tags") or []), *(profile.get("tags") or [])]))
    images = {**profile.get("images", {}), **bwiki.get("images", {})}
    for key in ("alt_map", "item_icons"):
        images[key] = {**profile.get("images", {}).get(key, {}), **bwiki.get("images", {}).get(key, {})}
    result["images"] = images
    skills = dict(profile.get("skills_by_slot", {}))
    for slot, title in bwiki.get("skills_by_slot", {}).items():
        if title and title != terms.get("skills", {}).get(slot):
            skills[slot] = title
    result["skills_by_slot"] = skills
    talents = {t["name"]: t for t in profile.get("talents", [])}
    for talent in bwiki.get("talents", []):
        title = profile_text(talent.get("name"))
        if title and (profile_text(talent.get("summary")) or title not in talents):
            talents[title] = talent
    result["talents"] = list(talents.values())
    potentials = {p["node_num"]: p.copy() for p in profile.get("potentials", [])}
    for p in bwiki.get("potentials", []):
        idx = p["node_num"]
        title, summary = profile_text(p.get("title")), profile_text(p.get("summary"))
        if idx == 5 and result.get("cep_pending_potential") == 5:
            if not (title and summary):
                continue
            result.pop("cep_pending_potential")
        node = potentials.setdefault(idx, {"node_num": idx})
        if title:
            node["title"] = title
        if summary:
            node["summary"] = summary
    result["potentials"] = list(potentials.values())
    return result

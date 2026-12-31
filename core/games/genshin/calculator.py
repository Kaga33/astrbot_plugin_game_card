"""观测枢与 Yatta 明细有分歧时，向国服养成计算器逐项核对。"""
from __future__ import annotations

import re

from ...material_steps import GENSHIN_SKILLS, valid_count, valid_label
from ...models import CatalogEntry
from ...quality import has_cjk
from ..hoyo_api import request_data
from ..hoyo_catalog import _CALC, _ELEMENTS, clean_name
from ..hoyo_profile import valid_profile

_URL = f"{_CALC}/e20200928calculate/v3/batch_compute"
_LEVELS = (20, 40, 50, 60, 70, 80)
_EXP = {104001, 104002, 104003}
_SLOTS = dict(zip(GENSHIN_SKILLS, ("0", "1", "3"), strict=True))


def _skill_group(entry: CatalogEntry, profile: dict, slot: str) -> int:
    skills = entry.raw["skill_list"]
    skill, = (s for s in skills if s["pos_name"] == slot)
    talent = profile["talent"][_SLOTS[slot]]
    group = skill["group_id"]
    name = clean_name(skill["name"]).removeprefix("普通攻击·")
    if (not valid_count(group) or sum(s["group_id"] == group for s in skills) != 1
            or skill["is_proud"] is not False or skill["max_level"] != 10
            or not valid_count(skill["id"]) or skill["id"] != talent["skillId"]
            or sum(s["id"] == skill["id"] for s in skills) != 1
            or not name or name != clean_name(talent["name"]).removeprefix("普通攻击·")):
        raise ValueError("养成计算器天赋与角色档案不符")
    return group


def _requests(entry: CatalogEntry, profile: dict, differences: list[dict]) -> list[dict]:
    if (entry.is_preview is not False or not re.fullmatch(r"[1-9][0-9]{0,9}", entry.entry_id)
            or not valid_profile("genshin", entry, profile)
            or entry.raw.get("content_id", entry.entry_id) != entry.entry_id):
        return []
    aid = entry.raw["avatar_id"]
    if entry.name.startswith("旅行者·"):
        aid = aid.partition("-")[0]
    elif aid in ("10000005", "10000007"):
        return []
    if not re.fullmatch(r"1[0-9]{7}", aid):
        return []
    element, = (k for k, v in _ELEMENTS.items() if v == entry.element)
    ascension = differences[0]["slot"] == "突破"
    items = []
    seen = set()
    for row in differences:
        slot, target = row["slot"], row["target"]
        wiki, yatta = row["wiki"], row["yatta"]
        if (not valid_count(target) or (slot, target) in seen or (slot == "突破") != ascension
                or wiki == yatta or wiki["摩拉"] != yatta["摩拉"]
                or any(not valid_count(n) for costs in (wiki, yatta) for n in costs.values())):
            return []
        seen.add((slot, target))
        item = {"avatar_id": int(aid), "element_attr_id": element, "from_user_sync": False}
        if ascension:
            level = _LEVELS[target - 1]
            item.update(avatar_level_current=level, avatar_level_target=level + 1, skill_list=[])
        else:
            if not 2 <= target <= 10:
                return []
            # 同一个 item 重复传同一 group_id，服务端会把最后一级费用复制给前几级。
            skill = {"id": _skill_group(entry, profile, slot), "level_current": target - 1, "level_target": target}
            item.update(avatar_level_current=90, avatar_level_target=90, skill_list=[skill])
        items.append(item)
    return items


def _read_step(query: dict, item: dict, result: dict, names: dict, difference: dict) -> dict[str, int]:
    talent = bool(query["skill_list"])
    field = "avatar_skill_consume" if talent else "avatar_consume"
    # 仅用分角色回包确认归属，不从汇总表推算任何一级的用量。
    sources = result["overall_material_consume"][field]
    if (result["has_user_info"] is not False or result["items"] != [item] or not sources
            or any([a["id"] for a in s["avatars"]] != [query["avatar_id"]] for s in sources)
            or item["weapon_consume"] != [] or item["reliquary_consume"] != []):
        raise ValueError("养成计算器返回了其他角色或装备")
    if talent:
        skill, = item["skills_consume"]
        expected = {k: str(v) for k, v in query["skill_list"][0].items()}
        materials = skill["consume_list"]
        if skill["skill_info"] != expected or item["avatar_consume"] != [] or materials != item[field]:
            raise ValueError("天赋组或升级区间不符")
    else:
        if item["skills_consume"] != [] or item["avatar_skill_consume"] != []:
            raise ValueError("突破混入天赋费用")
        materials = item[field]

    costs, ids = {}, set()
    for material in materials:
        key, name, count = material["id"], material["name"], material["num"]
        known = names[str(key)]
        if (not valid_count(key) or key in ids or not valid_count(count)
                or not valid_label(name) or not has_cjk(name) or name in costs
                or str(known.get("id", key)) != str(key) or known["name"] != name
                or (key == 202) != (name == "摩拉")):
            raise ValueError("材料编号、名称或数量无效")
        ids.add(key)
        costs[name] = count
    if 202 not in ids or (talent and ids & _EXP):
        raise ValueError("缺少摩拉或天赋混入经验")
    if not talent:
        # 跨一级包含经验和升级摩拉。只核对该次突破的材料，不做差额推算。
        if not ids & _EXP or costs["摩拉"] < difference["yatta"]["摩拉"]:
            raise ValueError("缺少升级经验或总费用低于突破费用")
        for key in ids & (_EXP | {202}):
            costs.pop(names[str(key)]["name"])
    # 突破没有回显等级。两份候选已通过同一档位的数量检查，响应也须满足该档位。
    expected_counts = [n for name, n in difference["yatta"].items() if talent or name != "摩拉"]
    if sorted(costs.values()) != sorted(expected_counts):
        raise ValueError("计算结果与升级档位不符")
    return costs


def verify_costs(entry: CatalogEntry, profile: dict, differences: list[dict], *,
                 proxy: str | None = None) -> list[dict[str, int]]:
    """仅查当前分组的少量分歧，一次批量请求。任一项无法核实时整组待补。"""
    if not isinstance(differences, list) or not 1 <= len(differences) <= 6:
        return []
    try:
        items = _requests(entry, profile, differences)
        if not items:
            return []
        data = request_data(_URL, headers={"Referer": "https://act.mihoyo.com/"}, proxy=proxy,
                            payload={"items": items, "lang": "zh-cn"}, section="items", timeout=8)
        if data["has_user_info"] is not False:
            return []
        steps = zip(items, data["items"], data["single_role_result"], differences, strict=True)
        return [_read_step(q, item, result, profile["items"], row) for q, item, result, row in steps]
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return []

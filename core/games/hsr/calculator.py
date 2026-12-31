"""逐个复核星铁晋阶分歧。计算器会混入升级费用，不能用来裁定信用点。"""
from __future__ import annotations

import re
import time

from ...material_steps import valid_count, valid_label
from ...models import CatalogEntry
from ...quality import has_cjk
from ..hoyo_api import request_data
from ..hoyo_catalog import _calc_name, _verified
from ..hoyo_profile import valid_profile

_API = "https://api-takumi.mihoyo.com/event/rpgcalc"
_ID = re.compile(r"[1-9][0-9]{0,9}")


def _targets(profile: dict, differences: list[dict]) -> list[tuple[int, dict, dict]]:
    """在请求前核实每条分歧对应的晋阶和原始物品编号。"""
    result = []
    seen = set()
    for diff in differences:
        target = diff["target"]
        if (diff["slot"] != "晋阶" or type(target) is not int or not 1 <= target <= 6 or target in seen):
            return []
        seen.add(target)
        wiki, yatta = diff["wiki"], diff["yatta"]
        level = (target + 1) * 10
        step, = (s for s in profile["upgrade"] if s["level"] == target - 1)
        costs = step["costItems"]
        if (type(step["level"]) is not int or step["maxLevel"] != level
                or wiki == yatta or wiki["信用点"] != yatta["信用点"]
                or costs["2"] != yatta["信用点"] or not all(_ID.fullmatch(k) for k in costs)
                or any(len(row) != (2 if target < 3 else 3) or not all(map(valid_count, row.values()))
                       for row in (wiki, yatta, costs))):
            return []
        result.append((level, costs, yatta))
    return result


def _materials(data: dict, costs: dict, yatta: dict, items: dict) -> dict[str, int]:
    if (data.get("coin_id") != "2" or data.get("skill_consume") != [] or data.get("equipment_consume") != []
            or data.get("user_owns_materials")):
        return {}
    seen, names, groups = set(), set(), set()
    result = {}
    for item in data["avatar_consume"]:
        key, name, quantity = item["item_id"], item["item_name"], item["num"]
        if (not _ID.fullmatch(key) or key in seen or not valid_label(name) or not has_cjk(name)
                or name in names or not valid_count(quantity)):
            return {}
        seen.add(key)
        names.add(name)
        group, purpose = item["item_group"], item["item_purpose"]
        if key == "2":
            if (group, purpose, name) != ("0", "通用货币", "信用点") or quantity < costs["2"]:
                return {}
        elif key == "213":
            # 只丢弃已确认的经验条目，避免误将陌生物品当作经验忽略。
            if (group, purpose, name) != ("1010", "角色经验材料", "漫游指南") or key in costs:
                return {}
        else:
            # 费用相同的材料也可能互换编号。按本次组表所用词典逐个核对，数量取国服回包。
            known = items.get(key)
            uses = purpose.replace("\\n", " ").split()
            if (not re.fullmatch(r"1100|14[0-9]{2}", group)
                    or "角色晋阶材料" not in uses or ("行迹材料" in uses) != group.startswith("14")
                    or not isinstance(known, dict) or str(known.get("id")) != key or known.get("name") != name
                    or key not in costs or costs[key] != yatta.get(name) or name == "信用点"):
                return {}
            # 国服补查的词典只有编号和名称。Yatta 另有分类时，两边也须吻合。
            if "tags" in known:
                category = "AvatarRank" if group == "1100" else "CommonMonsterDrop"
                if not isinstance(known["tags"], list) or category not in known["tags"]:
                    return {}
            groups.add(group[:2])
            result[name] = quantity
    expected = {"14"} if len(costs) == 2 else {"11", "14"}
    if not {"2", "213"} <= seen or groups != expected or result.keys() != yatta.keys() - {"信用点"}:
        return {}
    return result


def verify_costs(entry: CatalogEntry, profile: dict, differences: list[dict], *,
                 items: dict, proxy: str | None = None) -> list[dict[str, int]]:
    """只跨过当前晋阶所需的一级，按输入顺序返回非经验材料，任一项无法核实则整组暂缓。"""
    if (entry.is_preview is not False or not entry.element or not entry.raw.get("path")
            or not isinstance(differences, list) or not 1 <= len(differences) <= 6):
        return []
    deadline = time.monotonic() + 18

    def fetch(url, section, payload=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("星铁晋阶复核超时")
        return request_data(_API + url, headers={"Referer": "https://act.mihoyo.com/"}, proxy=proxy,
                            payload=payload, timeout=min(6, remaining), section=section)

    try:
        aid = entry.raw["avatar_id"]
        if (not _ID.fullmatch(aid) or not _ID.fullmatch(entry.entry_id)
                or entry.raw.get("content_id", entry.entry_id) != entry.entry_id
                or not valid_profile("hsr", entry, profile)):
            return []
        targets = _targets(profile, differences)
        if not targets:
            return []
        detail = fetch(f"/avatar/detail?item_id={aid}&change_target_level=0&lang=zh-cn", "avatar")
        avatar = detail["avatar"]
        if (detail.get("is_login") is not False or not _verified("hsr", avatar, entry.entry_id, entry.rarity)
                or _calc_name("hsr", avatar) != (entry.name, aid, entry.element, entry.raw["path"])):
            return []
        result = []
        for level, costs, yatta in targets:
            if deadline - time.monotonic() <= 1.5:
                raise TimeoutError("星铁晋阶复核超时")
            time.sleep(1.5)
            data = fetch("/compute?game=hkrpg", "avatar_consume", {
                "game": "hkrpg", "lang": "zh-cn", "skill_list": [],
                "avatar": {"item_id": aid, "cur_level": level, "target_level": level + 1},
            })
            row = _materials(data, costs, yatta, items)
            if not row:
                return []
            result.append(row)
        return result
    except (KeyError, TypeError, ValueError, AttributeError):
        return []

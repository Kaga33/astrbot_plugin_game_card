"""各游戏材料的计量口径。只有逐级明细与已保存的整组数量完全吻合才支持区间查询。"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass

WW_SKILLS = ("常态攻击", "共鸣技能", "共鸣回路", "共鸣解放", "变奏技能")
NTE_SKILLS = {"Basic Attack": "普通攻击", "Redirect Skill": "变轨技能",
              "Ultimate": "极轨终结", "Support Skill": "援护技"}
END_SKILLS = {"NormalAttack": "普通攻击", "NormalSkill": "战技",
              "ComboSkill": "连携技", "UltimateSkill": "终结技"}
GENSHIN_SKILLS = ("普通攻击", "元素战技", "元素爆发")
HSR_SKILLS = ("战技", "终结技", "天赋")
Amounts = dict[str, int]
Steps = dict[str, list[Amounts]]


@dataclass(frozen=True)
class Group:
    key: str
    title: str
    description: str
    # 等级区间表示从当前进度到目标进度，突破和专精从未突破（0）开始。
    start: int = 0
    end: int = 0
    slots: tuple[str, ...] = ()
    # 独立分组只统计整组，不参与技能等级区间。
    extras: tuple[str, ...] = ()
    # 星铁的忆灵和欢愉技仅对应特定命途。
    path: str = ""


@dataclass(frozen=True)
class Portion:
    """同一角色、同一材料组内的需求。整组包含额外项目，等级区间不包含。"""
    slot: str = ""
    interval: tuple[int, int] | None = None

    @property
    def whole(self) -> bool:
        return not self.slot and self.interval is None


def portion_costs(group: Group, steps: dict[str, Steps], part: Portion) -> Amounts:
    """取单项或区间的已核实用量。整组汇总由档案直接提供，可能还包括额外项目。"""
    if part.whole:
        raise ValueError("整组用量请使用档案汇总")
    totals: Counter[str] = Counter()
    for key in (part.slot,) if part.slot else group.slots:
        rows = steps[group.key][key]
        if part.interval:
            start, end = part.interval
            rows = rows[start - group.start:end - group.start]
        for row in rows:
            totals.update(row)
    return dict(totals)


def _runs(levels: set[int]):
    """只合并相邻的升级步骤，保留区间之间未选择的空档。"""
    for start in sorted(levels):
        if start - 1 not in levels:
            stop = start + 1
            while stop in levels:
                stop += 1
            yield start, stop


def distinct_portions(group: Group, requests: list[Portion]) -> list[Portion]:
    """对已验证的目标取并集。同级的不同技能、专精和升级都独立计费。"""
    if len(requests) == 1:
        return requests
    if any(part.whole for part in requests):
        return [Portion()]
    levels = {slot: set() for slot in group.slots}
    extras = set()
    for part in requests:
        if part.slot in group.extras:
            extras.add(part.slot)
            continue
        steps = range(*(part.interval or (group.start, group.end)))
        for slot in (part.slot,) if part.slot else group.slots:
            levels[slot].update(steps)
    # 五项技能同时升级的区间仍显示为一行，单独加点只显示多出的部分。
    common = set.intersection(*levels.values()) if levels else set()
    result = [Portion(interval=span) for span in _runs(common)]
    for slot, selected in levels.items():
        result.extend(Portion(slot, span) for span in _runs(selected - common))
    result.extend(Portion(slot) for slot in group.extras if slot in extras)
    return result


GROUPS = {
    "wuthering_waves": (
        Group("ascension_90", "突破", "六阶突破", 0, 6, ("突破",)),
        Group("skill_upgrade", "技能", "五项技能满级及分支", 1, 10, WW_SKILLS, ("分支",)),
    ),
    "nte": (
        Group("ascension", "突破", "六阶突破", 0, 6, ("突破",)),
        Group("skill_upgrade", "技能", "四项常规技能满级，不含被动", 1, 10, tuple(NTE_SKILLS.values())),
    ),
    "endfield": (
        Group("elite_materials", "精英化", "四阶精英化", 0, 4, ("精英化",)),
        Group("skill_materials", "技能", "四项技能 1 到 9 级", 1, 9, tuple(END_SKILLS.values())),
        Group("mastery_materials", "专精", "四项技能专精三", 0, 3, tuple(END_SKILLS.values())),
    ),
    "zzz": (
        Group("ascension_60", "晋升", "五阶晋升", 0, 5, ("晋升",)),
        Group("skill_upgrade", "技能", "核心技 F 和三项满级主动技能估算", extras=("核心技", "主动技能")),
    ),
    "genshin": (
        Group("ascension_90", "突破", "六阶突破至 90 级上限", 0, 6, ("突破",)),
        Group("skill_upgrade", "技能", "普通攻击、元素战技与元素爆发 1 到 10 级", 1, 10, GENSHIN_SKILLS),
    ),
    "hsr": (
        Group("ascension_80", "晋阶", "六阶晋阶至 80 级上限", 0, 6, ("晋阶",)),
        Group("basic_upgrade", "普攻", "普攻 1 到 6 级", 1, 6, ("普通攻击",)),
        Group("skill_upgrade", "技能", "战技、终结技与天赋 1 到 10 级", 1, 10, HSR_SKILLS),
        Group("memosprite_upgrade", "忆灵", "忆灵技与忆灵天赋 1 到 6 级", 1, 6,
              ("忆灵技", "忆灵天赋"), path="记忆"),
        Group("elation_upgrade", "欢愉技", "欢愉技 1 到 10 级", 1, 10, ("欢愉技",), path="欢愉"),
        Group("trace_nodes", "行迹节点", "额外能力与属性加成", extras=("额外能力", "属性加成")),
    ),
}


def active_groups(game_id: str, data: dict) -> tuple[Group, ...]:
    """按角色实际命途选择材料组。历史资料缺命途时只保留已有的专属组。"""
    groups = GROUPS.get(game_id, ())
    if game_id != "hsr":
        return groups
    ch, mats = data.get("character"), data.get("materials")
    path = ch.get("path") if isinstance(ch, dict) else None
    return tuple(g for g in groups if not g.path or g.path == path
                 or not path and isinstance(mats, dict) and g.key in mats)


def valid_label(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 64 and value == value.strip()
            and value.isprintable() and not any(c in value for c in "<>{}=/\\")
            and value not in {"未知", "暂无", "待补充", "undefined", "-", "?"})


def valid_count(value: object) -> bool:
    # 不接受 True、浮点数或上游的 1.6k 等展示用简写。
    return type(value) is int and 0 < value <= 10**12


def counts(items: object) -> Amounts:
    """同一来源的合计行必须逐项可用且不重复。"""
    if not isinstance(items, list):
        return {}
    result = {}
    for item in items:
        if not isinstance(item, dict):
            return {}
        name, n = item.get("name"), item.get("count")
        if not valid_label(name) or not valid_count(n) or name in result:
            return {}
        result[name] = n
    return result


def checked_steps(group: Group, items: object, raw: object) -> Steps:
    if not isinstance(raw, dict) or not raw or raw.keys() != set(group.slots + group.extras):
        return {}
    total = counts(items)
    if not total:
        return {}
    combined: Counter[str] = Counter()
    for slot, rows in raw.items():
        expected = 1 if slot in group.extras else group.end - group.start
        if not isinstance(rows, list) or len(rows) != expected:
            return {}
        for row in rows:
            if not isinstance(row, dict) or not row or not row.keys() <= total.keys():
                return {}
            if not all(valid_count(n) for n in row.values()):
                return {}
            combined.update(row)
    return raw if dict(combined) == total else {}


def attach_steps(game_id: str, materials: dict, groups: dict[str, Steps]) -> None:
    """可选字段不改变原攻略卡片的汇总组，残缺明细不写入新档案。"""
    verified = {}
    for group in GROUPS[game_id]:
        rows = checked_steps(group, materials.get(group.key), groups.get(group.key))
        if rows:
            verified[group.key] = rows
    if verified:
        materials["steps"] = verified
    else:
        materials.pop("steps", None)


def source_checks(game_id: str, data: dict, *, include_retained: bool = False) -> dict[str, list | None]:
    """只信任明确写出的空列表为核对一致。已损坏的记录按待核处理，旧版未核对的组不受影响。"""
    if game_id not in ("genshin", "hsr"):
        return {}
    meta = data.get("meta")
    if not isinstance(meta, dict):
        return {}
    checks = meta.get("material_checks", {})
    proofs = meta.get("material_verification", {})
    keys = ("ascension_90", "skill_upgrade") if game_id == "genshin" else ("ascension_80",)
    if not isinstance(checks, dict) or not isinstance(proofs, dict):
        return dict.fromkeys(keys)
    result = {k: checks[k] if isinstance(checks[k], list) else None for k in keys if k in checks}
    retained = meta.get("material_checks_retained")
    for key in keys:
        if key in proofs and not result.get(key):
            # 已保存第三方凭据时必有双源分歧。缺失或清空原差异不能恢复为“一致”。
            result[key] = None
        if include_retained and isinstance(retained, list) and key in retained:
            # 沿用的旧记录只用于保护已核实的用量，不能解除冲突或充当本次核对。
            result.setdefault(key, [])
    return result


def confirmed_source(group: Group, differences: list, method: str, costs: list) -> str:
    """每条有分歧的明细都须由同一来源支持。只可选中完整的一份表。"""
    if (not isinstance(differences, list) or not differences or not isinstance(costs, list)
            or len(costs) != len(differences)):
        return ""
    coin = {"ascension_80": "信用点", "ascension_90": "摩拉"}.get(group.key)
    candidates = {"wiki", "yatta"}
    seen = set()
    for diff, actual in zip(differences, costs):
        if not isinstance(diff, dict):
            return ""
        slot, target = diff.get("slot"), diff.get("target")
        if (slot not in group.slots or type(target) is not int or not group.start < target <= group.end
                or (slot, target) in seen):
            return ""
        seen.add((slot, target))
        wiki, yatta = diff.get("wiki"), diff.get("yatta")
        if wiki == yatta or any(not isinstance(row, dict) or not row
                                or not all(valid_label(k) and valid_count(v) for k, v in row.items())
                                for row in (wiki, yatta, actual)):
            return ""
        if method == "StarRailRes" and group.key == "ascension_80":
            # 此接口已逐阶比对其余物品 ID 和数量，只裁定信用点。
            if (set(actual) != {"信用点"} or "信用点" not in wiki or "信用点" not in yatta
                    or wiki | actual != yatta | actual):
                return ""
            actual = wiki | actual
        elif method == "calculator":
            # 跨越一个突破/晋阶门槛会混入升级货币。只采纳双方原本一致的费用。
            if coin:
                if coin in actual or coin not in wiki or wiki[coin] != yatta.get(coin):
                    return ""
                actual = {**actual, coin: wiki[coin]}
        else:
            return ""
        candidates = {key for key in candidates if diff[key] == actual}
    return next(iter(candidates)) if len(candidates) == 1 else ""


def comparison_fingerprint(group: Group, differences: list, steps: Steps, proof: dict) -> str:
    """绑定原始争议、复核回包与整组逐级用量。图标和汇总显示顺序不参与核对。"""
    payload = [proof["entry_id"], proof["avatar_id"], group.key, differences,
               proof["method"], proof["costs"], steps]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def verified_comparison(meta: dict, group: Group, differences: list | None, steps: Steps) -> str:
    """缓存读取时将核对记录重新绑定到角色、目标级和实际逐级表。"""
    proofs = meta.get("material_verification")
    proof = proofs.get(group.key) if isinstance(proofs, dict) else None
    if (not steps or not differences or not isinstance(proof, dict)
            or any(not meta.get(k) or meta[k] != proof.get(k) for k in ("entry_id", "avatar_id"))):
        return ""
    winner = confirmed_source(group, differences, proof.get("method"), proof.get("costs"))
    if (winner and proof.get("fingerprint") == comparison_fingerprint(group, differences, steps, proof)
            and all(steps[d["slot"]][d["target"] - group.start - 1] == d[winner] for d in differences)):
        return winner
    return ""


def material_conflicts(game_id: str, data: dict) -> set[str]:
    """已证实冲突的组不能用手填总量、失效的旧标记或不完整明细恢复。"""
    checks = source_checks(game_id, data)
    if not checks:
        return set()
    meta = data.get("meta") or {}
    materials = data.get("materials") if isinstance(data.get("materials"), dict) else {}
    steps = materials.get("steps") or {}
    overrides = meta.get("material_overrides") or []
    conflicts = set()
    for group in active_groups(game_id, data):
        if checks.get(group.key, []) == []:
            continue
        rows = checked_steps(group, materials.get(group.key), steps.get(group.key)) if isinstance(steps, dict) else {}
        if rows and (meta.get("overrides_applied") and isinstance(overrides, list) and group.key in overrides
                     or verified_comparison(meta, group, checks[group.key], rows)):
            continue
        conflicts.add(group.key)
    return conflicts


def _reported_gaps(game_id: str, data: dict) -> set[str]:
    """先保留来源明确报告的缺项，不能用逐阶表覆盖双语冲突等已知问题。"""
    meta = data.get("meta") or {}
    keys = {group.key for group in GROUPS.get(game_id, ())}
    if not isinstance(meta, dict):
        return keys
    if game_id != "zzz":
        return material_conflicts(game_id, data)
    partial = meta.get("hoyowiki_materials_partial", [])
    if (meta.get("schema_version") in (1, 2) or meta.get("hoyowiki_materials_pending")
            or not isinstance(partial, list) or any(not isinstance(k, str) or k not in keys for k in partial)):
        return keys
    result = set(partial)
    if meta.get("hoyowiki_ascension_unverified"):
        result.add("ascension_60")
    return result


def inspect_groups(game_id: str, data: dict) -> tuple[set[str], dict[str, Steps]]:
    """同时复核整组完整性与可拆分区间，避免手工修改后沿用旧的核实状态。"""
    mats = data.get("materials")
    raw = mats.get("steps") if isinstance(mats, dict) else None
    partial = _reported_gaps(game_id, data)
    verified = {}
    groups = active_groups(game_id, data)
    if isinstance(raw, dict):
        for group in groups:
            rows = checked_steps(group, mats.get(group.key), raw.get(group.key))
            if rows and group.key not in partial:
                verified[group.key] = rows
    # v2.7.2 也写 schema 3。它把任意已录入的晋升行相加，没有独立的全量凭据。
    # 未记录缺项不代表五阶齐全，保留已有数量作为下限，不影响独立的技能组。
    if game_id == "zzz" and "ascension_60" not in verified:
        partial.add("ascension_60")
    if game_id in ("genshin", "hsr"):
        # 两款游戏的合计直接来自逐级表。少一组或覆写后对不上时只显示下限。
        partial.update(group.key for group in groups if group.key not in verified)
    return partial, verified


def incomplete_groups(game_id: str, data: dict) -> set[str]:
    return inspect_groups(game_id, data)[0]


def verified_groups(game_id: str, data: dict) -> dict[str, Steps]:
    return inspect_groups(game_id, data)[1]


def same_material_profile(before: dict, after: dict) -> bool:
    return all(before.get(k) and before[k] == after.get(k) for k in ("entry_id", "avatar_id", "profile_name"))


def retain_material_checks(game_id: str, old: dict | None, new: dict) -> None:
    """仅当同一角色的逐级表原样保留时，才允许单源刷新补齐其他资料。"""
    meta = new["meta"]
    meta.pop("material_checks_retained", None)
    if not old or not isinstance(old.get("meta"), dict) or not same_material_profile(old["meta"], meta):
        return
    current = source_checks(game_id, new)
    checks = source_checks(game_id, old, include_retained=True)
    candidates = [key for key, rows in checks.items() if rows == [] and key not in current]
    if not candidates:
        return
    previous, updated = verified_groups(game_id, old), verified_groups(game_id, new)
    manual = meta.get("material_overrides")
    retained = [key for key in candidates if key in previous and previous[key] == updated.get(key)
                and not (isinstance(manual, list) and key in manual)]
    if retained:
        meta["material_checks_retained"] = retained

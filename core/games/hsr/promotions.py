"""只在星铁晋阶信用点有分歧时比对 StarRailRes 的六阶明细。"""
from __future__ import annotations

import time
from http.client import HTTPException
from pathlib import Path

from ...dict_cache import load_cached_dict, save_cached_dict
from ...material_steps import valid_count
from ...models import CatalogEntry
from ..hoyo_profile import valid_profile
from ..zzz.sources import http_get_json

_ROOTS = (
    "https://cdn.jsdelivr.net/gh/Mar-7th/StarRailRes@master/index_new/cn/",
    "https://raw.githubusercontent.com/Mar-7th/StarRailRes/master/index_new/cn/",
)


def _credits(entry: CatalogEntry, profile: dict, tables: dict, targets: list[int]) -> list[dict]:
    aid = entry.raw["avatar_id"]
    character, table = tables["characters"][aid], tables["character_promotions"][aid]
    types = profile["types"]
    if (character["id"] != aid or table["id"] != aid or character["name"] != entry.name
            or character["rarity"] != entry.rarity or entry.rarity not in (4, 5)
            or not character["path"] or character["path"] != types["pathType"]["id"]
            or not character["element"] or character["element"] != types["combatType"]["id"]):
        return []
    stages = table["materials"]
    if not isinstance(stages, list) or len(stages) != 7 or stages[-1] != []:
        return []
    credits = []
    for index, items in enumerate(stages[:6]):
        if not isinstance(items, list) or len(items) != (2 if index < 2 else 3):
            return []
        amounts = {r["id"]: r["num"] for r in items}
        if len(amounts) != len(items) or not all(map(valid_count, amounts.values())):
            return []
        step, = (s for s in profile["upgrade"] if s["level"] == index)
        credit = amounts.pop("2")
        expected = step["costItems"]
        # 不仅核对有分歧的数字，还要排除表格移位、角色错配和其他阶的新分歧。
        if (step["maxLevel"] != (index + 2) * 10 or amounts != {k: v for k, v in expected.items() if k != "2"}
                or index + 1 not in targets and credit != expected["2"]):
            return []
        credits.append(credit)
    return [{"信用点": credits[t - 1]} for t in targets]


def verify_credits(entry: CatalogEntry, profile: dict, differences: list[dict], *,
                   cache_dir: Path, proxy: str | None = None) -> list[dict]:
    if entry.is_preview is not False or not valid_profile("hsr", entry, profile):
        return []
    targets = []
    for diff in differences:
        t = diff["target"]
        if (diff["slot"] != "晋阶" or type(t) is not int or not 1 <= t <= 6 or t in targets
                or diff["wiki"]["信用点"] == diff["yatta"]["信用点"]
                or {**diff["wiki"], "信用点": 0} != {**diff["yatta"], "信用点": 0}):
            return []
        targets.append(t)
    if not targets:
        return []
    path = cache_dir / "starrailres_promotions_cn.json"
    cached = load_cached_dict(path)
    if cached and 0 <= time.time() - path.stat().st_mtime < 4 * 3600:
        try:
            if costs := _credits(entry, profile, cached, targets):
                return costs
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
    # 同一次下载的两份索引配套保存。不同步的旧索引不能用来消除新分歧。
    deadline = time.monotonic() + 18
    for root in _ROOTS:
        tables = {}
        try:
            for key in ("characters", "character_promotions"):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                tables[key] = http_get_json(root + key + ".json", proxy=proxy, timeout=min(6, remaining))
        except (OSError, ValueError, HTTPException):
            continue
        # 只在传输失败时更换地址，不因数据不符改选另一份结果。
        if costs := _credits(entry, profile, tables, targets):
            save_cached_dict(path, tables)
        return costs
    return []

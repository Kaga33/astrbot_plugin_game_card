"""外部词典持久缓存、资产 URL 指纹追踪与防降级覆盖保护（零 AstrBot 依赖）。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import http.client
import ipaddress
import json
import os
import urllib.error
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .aliases import safe_filename
from .material_steps import same_material_profile, source_checks, verified_groups
from .legacy_guides import replaces_default_order
from .storage import atomic_write_text, durable_write_text
from .quality import evaluate_card_quality, has_profile_mismatch, nte_guide_gaps


def is_retryable_http_error(exc: Exception) -> bool:
    """判断网络/HTTP 异常是否属于可退避重试的瞬态错误。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in {408, 429} or exc.code >= 500
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code in {408, 429} or code >= 500
    return isinstance(exc, (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, json.JSONDecodeError))


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def compute_url_hash(url: str) -> str:
    """计算资源 URL 的短哈希指纹（用于判断远程资产是否更新或升级）。"""
    return hashlib.sha1(str(url or "").strip().encode("utf-8")).hexdigest()[:16]


def load_cached_dict(cache_path: Path) -> dict[str, Any] | None:
    """安全加载本地持久化的外部词典 JSON 缓存，返回 data 字段或顶层字典。"""
    p = Path(cache_path)
    if not p.is_file() or p.stat().st_size == 0:
        return None
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(loaded, dict):
        return None
    if "data" in loaded and isinstance(loaded["data"], dict):
        return loaded["data"]
    return loaded


def save_cached_dict(cache_path: Path, payload: dict[str, Any], *, durable: bool = False) -> None:
    """原子持久化外部词典数据至磁盘缓存。"""
    p = Path(cache_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    envelope = {
        "saved_at": _now_iso(),
        "data": payload,
    }
    write = durable_write_text if durable else atomic_write_text
    write(p, json.dumps(envelope, ensure_ascii=False, indent=2))


def load_url_manifest(manifest_path: Path) -> dict[str, str]:
    """加载相对路径到 URL 指纹的映射，保留 @verified/ 下的实际下载记录。"""
    p = Path(manifest_path)
    if not p.is_file() or p.stat().st_size == 0:
        return {}
    try:
        loaded = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(loaded, dict):
        return {}
    return {str(k): str(v) for k, v in loaded.items() if k and v}


def save_url_manifest(manifest_path: Path, manifest: dict[str, str]) -> None:
    """原子写入资产 URL 指纹映射表。"""
    p = Path(manifest_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps(manifest, ensure_ascii=False, indent=2))


def should_redownload_asset(
    dest_path: Path,
    url: str,
    manifest: dict[str, str] | None,
    rel_key: str,
    *,
    redownload_if_untracked: bool = True,
) -> bool:
    """判断本地资产是否缺失或来源 URL 已变更需要重新下载覆盖。"""
    if not url:
        return False
    p = Path(dest_path)
    if not p.is_file() or p.stat().st_size == 0:
        return True
    if manifest is None or not rel_key:
        return False
    if rel_key not in manifest:
        return redownload_if_untracked
    return manifest[rel_key] != compute_url_hash(url)


def seed_url_manifest_entry(
    manifest: dict[str, str] | None,
    rel_key: str,
    url: str,
) -> None:
    """在存量文件尚未追踪时平滑补种 URL 哈希（不触发重复下载）。"""
    if manifest is None or not rel_key or not url:
        return
    if rel_key not in manifest:
        manifest[rel_key] = compute_url_hash(url)


def update_url_manifest_entry(
    manifest_path: Path | None,
    manifest: dict[str, str] | None,
    rel_key: str,
    url: str,
) -> None:
    """更新并落盘单个资产的 URL 指纹记录。"""
    if manifest is None or not rel_key or not url:
        return
    new_hash = compute_url_hash(url)
    if manifest.get(rel_key) == new_hash:
        return
    manifest.pop(f"@verified/{rel_key}", None)
    manifest[rel_key] = new_hash
    if manifest_path is not None:
        save_url_manifest(manifest_path, manifest)


def _profile_coverage(data: dict[str, Any], *, compare_counts: bool = True) -> dict[str, int]:
    """比较同一类资料的完整性，防止一类新增掩盖另一类丢失。"""
    ch = data.get("character") or {}
    fields = ("portrait_local", "portrait_stand_local", "portrait_bg_local", "element_icon_local",
              "class_icon_local", "specialty_icon_local", "role_icon_local", "weapon_type_icon_local",
              "arc_icon_local")
    counts = {key: 1 for key in fields if ch.get(key)}
    echoes = data.get("echoes") or {}
    # 旧卡只保存了一个全局主声骸。即使新版调整了展示顺序，也要能找到它。
    primary = echoes.get("main_echo") or {}
    if isinstance(primary, dict) and primary.get("name"):
        for field in ("name", "note", "icon_local"):
            if primary.get(field):
                counts[f"echo:{primary['name']}:{field}" if compare_counts else f"echo:{field}"] = 1
    for group in echoes.get("sets") or []:
        if not isinstance(group, dict):
            continue
        for option in group.get("main_echoes") or []:
            if not isinstance(option, dict) or not option.get("name"):
                continue
            # 同一修订中，另一套或另一只新增的主声骸不能抵消已核实的资料丢失。
            key = f"main_echo:{group.get('name')}:{option['name']}" if compare_counts else "main_echo"
            for field in ("name", "note", "icon_local"):
                if option.get(field):
                    counts[f"{key}:{field}"] = 1
                    counts[f"echo:{option['name']}:{field}" if compare_counts else f"echo:{field}"] = 1
    for section, group in data.items():
        if isinstance(group, dict):
            for field in ("items", "sets", "priority", "four_pc", "main_stats"):
                if group.get(field):
                    counts[f"{section}:{field}"] = 1
    partial = (data.get("meta") or {}).get("hoyowiki_materials_partial") or []
    for name, group in (data.get("materials") or {}).items():
        if isinstance(group, list) and group:
            # 跨版本可能合并材料。同版本缺项或来源明确标注为不完整时不能覆盖旧清单。
            counts[f"materials:{name}"] = len(group) if compare_counts else 1
            if name not in partial:
                counts[f"materials_complete:{name}"] = 1
            if all(isinstance(mat, dict) and mat.get("icon_local") for mat in group):
                counts[f"material_icons:{name}"] = 1
    for key in ("potentials", "awakenings", "mindscapes", "resonances", "resonance_chains", "skills"):
        group = (data.get("skills") or {}).get("priority") if key == "skills" else ch.get(key)
        items = [item for item in group or [] if isinstance(item, dict)]
        if key == "mindscapes" and items:
            from .games.zzz.sources import index_mindscapes, mindscape_title

            # 另一阶的新增项不能抵消这阶丢失的内容。纯编号不算已核实的标题。
            for idx, node in index_mindscapes(group).items():
                for field, value in (("titles", mindscape_title(node)), ("text", node.get("summary")),
                                     ("icons", node.get("icon_local"))):
                    if str(value or "").strip():
                        counts[f"{field}:mindscapes:{idx}"] = 1
            continue
        counts[f"icons:{key}"] = sum(bool(item.get("icon_local")) for item in items)
        if key == "potentials":
            counts["potential_stages"] = sum(bool(item.get("stage_icon_local")) for item in items)
        if key != "skills":
            # “意象影画 1”等旧版占位标题没有正文，不能阻止新资料替换。
            counts[f"titles:{key}"] = sum(bool(item.get("title") and item.get("summary")) for item in items)
            counts[f"text:{key}"] = sum(bool(item.get("summary")) for item in items)
    return counts


def _nte_complete_icons(data: dict[str, Any]) -> set[str]:
    """阵容和装备可能调整，只比较是否全员有图，不要求候选数量固定。"""
    members = [m for team in (data.get("teams") or {}).get("items") or [] if isinstance(team, dict)
               for m in team.get("members") or []]
    groups = {
        "teammates": (members, "avatar_local"),
        "arcs": ((data.get("arcs") or {}).get("items"), "icon_local"),
        "sets": ((data.get("cartridges") or {}).get("sets"), "icon_local"),
        "passives": ((data.get("skills") or {}).get("passives"), "icon_local"),
    }
    return {key for key, (items, icon) in groups.items()
            if items and all(isinstance(item, dict) and item.get(icon) for item in items)}


def _align_legacy_mindscapes(old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """旧版短表曾依次前移并在末尾补空行。仅在比较覆盖时按唯一真名还原阶数。"""
    from .games.zzz.sources import index_mindscapes, mindscape_title

    before, after = old.get("meta") or {}, new.get("meta") or {}
    if (before.get("schema_version") != 3 or before.get("zzz_guide_version") != 1
            or after.get("schema_version") != 3 or after.get("zzz_guide_version") != 1
            or before.get("overrides_applied") or after.get("overrides_applied")
            or not before.get("entry_id") or before["entry_id"] != after.get("entry_id")
            or before.get("hoyowiki_id") != after.get("hoyowiki_id")):
        return old
    character = old.get("character") or {}
    rows = character.get("mindscapes")
    current = (new.get("character") or {}).get("mindscapes")
    if (len(index_mindscapes(rows)) != 6 or len(rows) != 6 or rows[-1].get("title") != "意象影画 6"
            or len(index_mindscapes(current)) != 6 or len(current) != 6):
        return old
    stages = {mindscape_title(n): n.get("node_num") for n in current}
    if len(stages) != 6 or "" in stages or None in stages.values():
        return old
    aligned = []
    for i, node in enumerate(rows, 1):
        if node.get("node_num") != i:
            return old
        if node.get("title") == f"意象影画 {i}" and not node.get("summary") and not node.get("icon_local"):
            continue
        # 旧表必须是新表的有序子序列，且所有空行都在末尾。
        stage = stages.get(mindscape_title(node))
        if not stage or i != len(aligned) + 1 or (aligned and stage <= aligned[-1]["node_num"]):
            return old
        aligned.append({**node, "node_num": stage})
    if not aligned or aligned[-1]["node_num"] == len(aligned):
        return old
    return {**old, "character": {**character, "mindscapes": aligned}}


def _unchanged_legacy_materials(old: dict[str, Any], new: dict[str, Any], group: str) -> bool:
    """ZZZ v2 从未区分已知部分和完整清单。只接受逐项可证明无损的标注更新。"""
    if ((old.get("meta") or {}).get("schema_version") != 2
            or (new.get("meta") or {}).get("schema_version") != 3):
        return False

    def rows(data: dict[str, Any]) -> Counter[tuple[str, int, bool]]:
        result: Counter[tuple[str, int, bool]] = Counter()
        for item in (data.get("materials") or {}).get(group) or []:
            if not isinstance(item, dict):
                return Counter()
            name, count = item.get("name"), item.get("count")
            if not isinstance(name, str) or not name.strip() or type(count) is not int or count <= 0:
                return Counter()
            result[name.strip(), count, bool(item.get("icon_local"))] += 1
        return result

    before = rows(old)
    return bool(before) and before == rows(new)


def card_regressions(
    old_json: dict[str, Any] | None,
    new_json: dict[str, Any],
    *,
    game_id: str = "",
) -> list[str]:
    """返回实际阻止覆盖的项目，避免把所有信息损失都报告为缺少材料。"""
    if has_profile_mismatch(game_id, new_json):
        return ["profile_mismatch"]
    if not isinstance(old_json, dict) or not old_json:
        return []
    old_meta = old_json.get("meta") if isinstance(old_json.get("meta"), dict) else {}
    new_meta = new_json.get("meta") or {}
    gid = (
        game_id
        or str(new_meta.get("game_id") or "")
        or str(old_meta.get("game_id") or "")
    )
    new_issues = evaluate_card_quality(gid, new_json)
    if "profile_mismatch" in new_issues:
        return ["profile_mismatch"]
    intended_name = str((new_json.get("character") or {}).get("name") or "")
    if has_profile_mismatch(gid, old_json, file_stem=safe_filename(intended_name)):
        return new_issues
    old_issues = evaluate_card_quality(gid, old_json)
    reasons = [issue for issue in new_issues if issue not in old_issues]
    if "degraded_sync" in reasons and new_meta.get("quality_issues"):
        reasons = list(dict.fromkeys([*new_meta["quality_issues"], *reasons]))
    if gid == "wuthering_waves" and new_meta.get("ww_source_revision") and not old_meta.get("ww_source_revision"):
        from .games.wuthering_waves.parser import verified_legacy_view
        old_json = verified_legacy_view(old_json)
    old_skills = old_json.get("skills") or {}
    old_order = old_skills.get("priority_text")
    if (gid == "zzz" and not old_meta.get("zzz_guide_version") and not old_meta.get("overrides_applied")
            and new_meta.get("zzz_guide_version") and old_order == "核心技 > 普通攻击 > 特殊技 > 连携技"):
        # 这个固定顺序在旧版缺 skillOrder 时也会生成。保留可核实的技能图标。
        old_order = ""
        if not any(sk.get("icon_local") for sk in old_skills.get("priority") or []):
            old_json = {**old_json, "skills": {}}
    if (old_order and not (new_json.get("skills") or {}).get("priority_text")
            and not replaces_default_order(gid, old_json, new_json)):
        reasons.append("coverage_lost:skills:priority_text")
    if gid == "zzz" and old_meta.get("zzz_guide_version"):
        if (old_json.get("character") or {}).get("rarity_grade") and not (new_json.get("character") or {}).get("rarity_grade"):
            reasons.append("coverage_lost:rarity_grade")
        known = {item.get("name") for item in (old_json.get("w_engines") or {}).get("items") or []
                 if item.get("rarity_grade")}
        if any(item.get("name") in known and not item.get("rarity_grade")
               for item in (new_json.get("w_engines") or {}).get("items") or []):
            reasons.append("coverage_lost:w_engine_rarity")
    if (gid in ("zzz", "wuthering_waves") and new_meta.get("guide_pending")
            and not old_meta.get("guide_pending") and (old_meta.get("zzz_guide_version") or old_meta.get("ww_source_revision"))):
        if gid == "zzz":
            from .games.zzz.sources import guide_gaps

            # 旧版未标记部分影画缺失。按同一套规则复核，逐阶损失由下方覆盖检查拦截。
            if not (guide_gaps(old_json) == guide_gaps(new_json) == ["mindscapes"]):
                reasons.append("coverage_lost:guide")
        else:
            reasons.append("coverage_lost:guide")
    if (gid == "nte" and new_meta.get("nte_rate_pending")
            and "异环信息站" in (old_meta.get("profile_sources") or [])):
        reasons.append("coverage_lost:awakening_rate")
    if (gid == "nte" and not old_meta.get("guide_pending")
            and (new_meta.get("guide_pending") or (old_meta.get("cn_guide") and nte_guide_gaps(new_json)))
            and (old_json.get("skills") or {}).get("priority_text")
            and (old_json.get("arcs") or {}).get("items")
            and (old_json.get("cartridges") or {}).get("sets")
            and (old_json.get("teams") or {}).get("items")):
        reasons.append("coverage_lost:guide")
    if gid == "nte" and old_meta.get("cn_guide"):
        for key in sorted(_nte_complete_icons(old_json) - _nte_complete_icons(new_json)):
            reasons.append(f"coverage_lost:icons:{key}")
    old_steps, new_steps = verified_groups(gid, old_json), verified_groups(gid, new_json)
    for group in sorted(old_steps.keys() - new_steps.keys()):
        reasons.append(f"coverage_lost:material_steps:{group}")
    old_rev, new_rev = old_meta.get("catalog_update_at"), new_meta.get("catalog_update_at")
    compare_counts = not (old_rev and new_rev and old_rev != new_rev)
    old_coverage = _profile_coverage(old_json, compare_counts=compare_counts)
    new_coverage = _profile_coverage(new_json, compare_counts=compare_counts)
    if gid in ("genshin", "hsr"):
        from .games.hoyo_quality import coverage, lost_team_context, needs_team_review, unrelated_team_icons
        # 预检和落盘都对照当前旧档。单源刷新不能清除已知分歧，也不能替换双源一致的用量。
        old_checks = source_checks(gid, old_json, include_retained=True)
        new_checks = source_checks(gid, new_json)
        retained = new_meta.get("material_checks_retained")
        overrides = new_meta.get("material_overrides")
        for key, differences in old_checks.items():
            if new_checks.get(key) is not None:
                continue
            if (new_meta.get("overrides_applied") and isinstance(overrides, list) and key in overrides
                    and key in new_steps):
                continue
            if differences != []:
                reasons.append(f"unresolved_material_conflict:{key}")
            elif key in old_steps and not (
                isinstance(retained, list) and key in retained and old_steps[key] == new_steps.get(key)
                and same_material_profile(old_meta, new_meta)
            ):
                reasons.append(f"coverage_lost:material_check:{key}")
        old_coverage.update(coverage(gid, old_json))
        new_coverage.update(coverage(gid, new_json))
        if gid == "genshin":
            if needs_team_review(gid, old_json) and new_coverage.get("guide"):
                # 旧版混入其他玩法的队伍不计作已核实的完整阵容。
                old_coverage.pop("team:icons", None)
            elif new_coverage.get("guide") and old_coverage.get("team:icons"):
                old_coverage["team:icons"] -= unrelated_team_icons(old_json, new_json)
            if lost_team_context(old_json, new_json):
                reasons.append("coverage_lost:team_context")
    if gid == "zzz":
        aligned = _align_legacy_mindscapes(old_json, new_json)
        if aligned is not old_json:
            corrected = _profile_coverage(aligned, compare_counts=compare_counts)
            # 新版六阶正文齐备时才解除旧错位的限制，否则同时保护原位和同名节点。
            if all(new_coverage.get(f"text:mindscapes:{i}") for i in range(1, 7)):
                old_coverage = corrected
            else:
                old_coverage.update(corrected)
    for key, count in old_coverage.items():
        if new_coverage.get(key, 0) >= count:
            continue
        if gid == "nte" and old_meta.get("schema_version") == 1 and key == "cartridges:main_stats":
            from .games.nte.legacy import retired_stats
            # 提交时逐项比对当前旧档案，归档缺失、过期或不完整时仍保留旧卡。
            archived = (new_json.get("cartridges") or {}).get("legacy_stats")
            if archived and archived == retired_stats(old_json, new_json):
                continue
        if (gid == "zzz" and key.startswith("materials_complete:")
                and _unchanged_legacy_materials(old_json, new_json, key.split(":", 1)[1])):
            continue
        reasons.append(f"coverage_lost:{key}")
    return reasons


def should_preserve_existing_card(
    old_json: dict[str, Any] | None,
    new_json: dict[str, Any],
    *,
    game_id: str = "",
) -> bool:
    """防回退覆盖保护。预检与落盘复查共用同一组规则。"""
    return bool(card_regressions(old_json, new_json, game_id=game_id))


def resolve_rsc_value(
    val: Any,
    rsc_lines: dict[str, str],
    *,
    expect_type: type | None = None,
) -> Any:
    """解析 Next.js RSC 引用并清洗 '$undefined' 等占位字符串，防止 str.get 崩溃。"""
    cur = val
    seen = set()
    while True:
        if isinstance(cur, str):
            s = cur.strip()
            if not s or s in ("$undefined", "$NaN", "$Infinity", "$-Infinity"):
                cur = None
                break
            if s.startswith("$") and len(s) <= 8:
                ref_id = s[1:]
                if ref_id in rsc_lines and ref_id not in seen:
                    seen.add(ref_id)
                    cur = rsc_lines[ref_id].strip()
                    if cur.startswith('"'):
                        try:
                            cur = json.loads(cur)
                        except ValueError:
                            cur = None
                    continue
                cur = None
                break
            if s.startswith(("{", "[")):
                try:
                    cur = json.loads(s)
                    continue
                except Exception:
                    pass
            break
        break

    if expect_type is dict:
        return cur if isinstance(cur, dict) else {}
    if expect_type is list:
        if not isinstance(cur, list):
            return []
        return [x for x in cur if isinstance(x, dict)]
    return cur


def first_asset_url(*candidates: Any) -> str:
    """跳过 RSC 占位、相对引用和坏地址，保留第一个可下载的图片 URL。"""
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in candidate):
            continue
        url = candidate.strip()
        if url.startswith("//"):
            url = "https:" + url
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or "").rstrip(".").lower()
            if host == "localhost" or host.endswith(".localhost"):
                continue
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                if not address.is_global or address.is_multicast:
                    continue
            if (parsed.scheme in {"http", "https"} and host and parsed.username is None
                    and not any(ch.isspace() for ch in parsed.netloc) and parsed.port != 0):
                return url
        except ValueError:
            continue
    return ""


def _can_decode_image(path: Path) -> bool:
    """复核失败时才解码，损坏的旧图不能阻止其他来源补图。"""
    try:
        from PIL import Image

        with Image.open(path) as image:
            image.load()
        return True
    except Exception:
        return False


class AssetLocalizer:
    """批量收集并并发本地化图片资产，支持 URL 指纹增量跳过与失败负缓存。"""

    def __init__(
        self,
        game_paths: Any | None,
        *,
        url_manifest: dict[str, str] | None = None,
        failed_urls: set[str] | None = None,
        download_fn: Any = None,
    ):
        self.game_paths = game_paths
        self.manifest_path: Path | None = (
            (game_paths.assets_dir / ".url_manifest.json") if game_paths is not None else None
        )
        self.url_manifest: dict[str, str] | None = (
            url_manifest
            if url_manifest is not None
            else (load_url_manifest(self.manifest_path) if self.manifest_path is not None else None)
        )
        self.failed_urls: set[str] = failed_urls if failed_urls is not None else set()
        self.download_fn = download_fn
        self.failed_jobs: set[tuple[str, str]] = set()
        self._primary_sources: dict[str, str] = {}
        self._broken_paths: set[str] = set()
        self._jobs: list[tuple[dict[str, Any], str, str, str, bool]] = []

    def bind(
        self,
        target: dict[str, Any],
        field_key: str,
        url: str,
        rel_path: str,
        *,
        redownload_if_untracked: bool | None = None,
        verify_source: bool = False,
    ) -> None:
        # RSC 的 $undefined 等占位不是图片。不能交给下载器，也不能写入 URL 指纹。
        url = first_asset_url(url)
        if not url or self.game_paths is None:
            target[field_key] = ""
            return
        dest = self.game_paths.data_dir / rel_path
        if (Path(rel_path).is_absolute() or ".." in Path(rel_path).parts or dest.is_symlink()
                or not dest.resolve().is_relative_to(self.game_paths.assets_dir.resolve())):
            target[field_key] = ""
            return
        if redownload_if_untracked is None:
            redownload_if_untracked = rel_path.endswith(("/portrait.png", "/stand.png"))
        if verify_source:
            self._primary_sources.setdefault(rel_path, url)
        self._jobs.append((target, field_key, url, rel_path, redownload_if_untracked))

    def flush(self, *, max_workers: int = 6, save_manifest: bool = True) -> None:
        self.failed_jobs.clear()
        if not self._jobs or self.game_paths is None or self.download_fn is None:
            self._jobs.clear()
            return
        unique_downloads: dict[str, tuple[str, Path, bool]] = {}
        results: dict[str, str] = {}
        rechecking: set[str] = set()

        def failed(rel: str, url: str, dest: Path) -> None:
            self.failed_urls.add(url)
            usable = rel not in self._broken_paths and dest.is_file() and dest.stat().st_size > 0
            if usable and rel in self._primary_sources and not _can_decode_image(dest):
                self._broken_paths.add(rel)
                usable = False
            if not usable or rel not in rechecking:
                self.failed_jobs.add((rel, url))
            results[rel] = rel if usable else ""

        for _, _, url, rel_path, untracked_flag in self._jobs:
            if rel_path in results or rel_path in unique_downloads:
                continue
            dest = self.game_paths.data_dir / rel_path
            existing_ok = dest.is_file() and dest.stat().st_size > 0
            need_dl = rel_path in self._broken_paths or should_redownload_asset(
                dest,
                url,
                self.url_manifest,
                rel_path,
                redownload_if_untracked=untracked_flag,
            )
            # 旧下载器可能将备用图记在主图名下。仅复核受影响的路径，
            # 不给无记录的旧文件补种来源，也不让复核失败触发小图覆盖。
            if existing_ok and self._primary_sources.get(rel_path) == url and self.url_manifest is not None:
                recorded = self.url_manifest.get(rel_path)
                verified = self.url_manifest.get(f"@verified/{rel_path}")
                if not recorded or (not need_dl and verified != recorded):
                    rechecking.add(rel_path)
                    need_dl = True
            if need_dl and url in self.failed_urls:
                failed(rel_path, url, dest)
                continue
            if not need_dl and existing_ok:
                seed_url_manifest_entry(self.url_manifest, rel_path, url)
                results[rel_path] = rel_path
            else:
                unique_downloads[rel_path] = (url, dest, need_dl)

        if unique_downloads:

            def _run_one(item: tuple[str, tuple[str, Path, bool]]) -> tuple[str, str, bool]:
                rel_p, (u, d, force_dl) = item
                try:
                    ok = bool(self.download_fn(u, d, force=force_dl)) and d.is_file() and d.stat().st_size > 0
                except Exception:
                    # 下载器可由各适配器注入，单张异常不能抹掉同批成功项的指纹。
                    ok = False
                return rel_p, u, ok

            if max_workers > 1 and len(unique_downloads) > 1:
                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(max_workers, len(unique_downloads))
                ) as pool:
                    done_list = list(pool.map(_run_one, unique_downloads.items()))
            else:
                done_list = [_run_one(it) for it in unique_downloads.items()]

            for rel_p, u, ok in done_list:
                if ok:
                    self._broken_paths.discard(rel_p)
                    update_url_manifest_entry(None, self.url_manifest, rel_p, u)
                    if rel_p in self._primary_sources and self.url_manifest is not None:
                        self.url_manifest[f"@verified/{rel_p}"] = self.url_manifest[rel_p]
                    results[rel_p] = rel_p
                else:
                    failed(rel_p, u, self.game_paths.data_dir / rel_p)

        for target, field_key, _, rel_path, _ in self._jobs:
            target[field_key] = results.get(rel_path, "")
        self._jobs.clear()

        if save_manifest and self.manifest_path is not None and self.url_manifest is not None:
            save_url_manifest(self.manifest_path, self.url_manifest)


def trim_transparent_image(im: Any, *, alpha_threshold: int = 8) -> Any:
    """裁剪 PNG/WebP 立绘四周多余透明留白，保留 2px 抗锯齿缓冲且贴边底边不补缝。"""
    if getattr(im, "mode", "") == "P" and "transparency" in getattr(im, "info", {}):
        im = im.convert("RGBA")
    if "A" not in im.getbands():
        return im

    alpha = im.getchannel("A")
    mask = alpha.point(lambda a: 255 if a > alpha_threshold else 0)
    bbox = mask.getbbox()
    if bbox is None:
        return im

    left, top, right, bottom = bbox
    w, h = im.size
    if (right - left) < 16 or (bottom - top) < 16:
        return im

    l = max(0, left - 2)
    t = max(0, top - 2)
    r = min(w, right + 2)
    b = h if bottom >= h - 2 else min(h, bottom + 2)
    if (w - (r - l)) < 8 and (h - (b - t)) < 8:
        return im
    return im.crop((l, t, r, b))


def trim_portrait_file_if_needed(img_path: Path) -> bool:
    """对本地立绘 PNG/WebP 原地裁剪多余透明留白（幂等，无显著留白时不改写磁盘）。"""
    import threading
    from PIL import Image

    p = Path(img_path)
    if not p.is_file() or p.stat().st_size == 0:
        return False

    tmp_path = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp.png")
    try:
        with Image.open(p) as im:
            orig_size = im.size
            trimmed = trim_transparent_image(im)
            if trimmed.size == orig_size:
                return False
            if trimmed.mode not in ("RGB", "RGBA"):
                trimmed = trimmed.convert("RGBA")
            if p.suffix.lower() == ".webp":
                trimmed.save(tmp_path, format="WEBP", lossless=True)
            else:
                trimmed.save(tmp_path, format="PNG")
        os.replace(tmp_path, p)
        return True
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def files_have_same_content(path_a: Path, path_b: Path) -> bool:
    """快速判断两个本地文件路径是否指向相同内容（同路径或大小+SHA256一致）。"""
    try:
        ra = Path(path_a).resolve()
        rb = Path(path_b).resolve()
        if not ra.is_file() or not rb.is_file():
            return False
        if ra == rb:
            return True
        if ra.stat().st_size != rb.stat().st_size:
            return False
        ha = hashlib.sha256(ra.read_bytes()).hexdigest()
        hb = hashlib.sha256(rb.read_bytes()).hexdigest()
        return ha == hb
    except OSError:
        return False


def are_same_portrait_assets(portrait_path: Path, stand_path: Path) -> bool:
    """判断背景图与前景立绘是否同源（兼容前景 stand.png 已被裁剪后的二次渲染识别）。"""
    if files_have_same_content(portrait_path, stand_path):
        return True
    try:
        pa = Path(portrait_path)
        pb = Path(stand_path)
        if not pa.is_file() or not pb.is_file() or pa.stat().st_size == 0 or pb.stat().st_size == 0:
            return False
        from PIL import Image

        with Image.open(pa) as im_p, Image.open(pb) as im_s:
            has_alpha = "A" in im_p.getbands() or (
                getattr(im_p, "mode", "") == "P" and "transparency" in getattr(im_p, "info", {})
            )
            if not has_alpha:
                return False
            trimmed_p = trim_transparent_image(im_p)
            trimmed_s = trim_transparent_image(im_s)
            if trimmed_p.size != trimmed_s.size:
                return False
            return trimmed_p.convert("RGBA").tobytes() == trimmed_s.convert("RGBA").tobytes()
    except Exception:
        return False

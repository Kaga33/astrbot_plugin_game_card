"""共享国服目录门控和离线提交路径，游戏特有的解析、配装和材料仍按游戏区分。"""
from __future__ import annotations

import random
import time
from contextlib import ExitStack
from pathlib import Path

from ..aliases import CatalogAliasResolver, safe_filename, select_sync_targets
from ..card_transaction import recover_game
from ..dict_cache import card_regressions
from ..material_steps import active_groups, incomplete_groups, material_conflicts, retain_material_checks
from ..models import CatalogEntry, ReadinessResult
from ..paths import GameRuntimePaths, RuntimePaths, get_runtime_paths
from ..renderer import create_jinja_env, get_template_hash, render_and_commit_character, render_local_cards
from ..sync_result import read_local_profile
from .base import BaseGameAdapter, CardDeliveryHeld
from .hoyo_card import PROFILE_CHECK_REVISION, assemble, knowledge_base
from .hoyo_catalog import fetch_catalog
from .hoyo_quality import SECTIONS, clean_cached_profile, guide_gaps, missing_base_stats, needs_team_review, rows, sourced


class HoyoAdapter(BaseGameAdapter):
    tracks_previews = True
    schema_version = 1

    def get_resolver(self, *, runtime_paths: RuntimePaths | GameRuntimePaths | None = None) -> CatalogAliasResolver:
        return CatalogAliasResolver(self.get_aliases_paths(runtime_paths=runtime_paths))

    def probe_catalog(self, *, proxy: str | None = None, timeout: float = 15.0) -> list[CatalogEntry]:
        return fetch_catalog(self.game_id, proxy=proxy, timeout=timeout)

    def check_guide_readiness(self, char_json: dict) -> ReadinessResult:
        missing = guide_gaps(self.game_id, char_json)
        if (char_json.get("meta") or {}).get("guide_pending"):
            missing.append("guide_pending")
        missing.extend(self.evaluate_quality(char_json))
        return ReadinessResult(not missing, list(dict.fromkeys(missing)))

    def block_incomplete_push(self, char_json: dict) -> bool:
        # 即使群主放宽推送要求，也不能发送仅有档案、错配或残缺的攻略。
        return not self.check_guide_readiness(char_json).ready

    def needs_profile_update(self, char_json: dict) -> bool:
        meta = char_json.get("meta") or {}
        return (meta.get("schema_version") != self.schema_version or not meta.get("avatar_id")
                or not meta.get("entry_id") or not self.check_guide_readiness(char_json).ready)

    def needs_display_review(self, char_json: dict) -> bool:
        meta = char_json.get("meta") or {}
        return (self.needs_recommendation_review(char_json)
                or (missing_base_stats(self.game_id, char_json)
                    and meta.get("profile_check_revision") not in (2, PROFILE_CHECK_REVISION))
                or any(i.startswith("dirty_wiki_markup:") for i in self.evaluate_quality(char_json)))

    def profile_check_is_current(self, char_json: dict) -> bool:
        revision = (char_json.get("meta") or {}).get("profile_check_revision")
        if revision == PROFILE_CHECK_REVISION:
            return True
        if material_conflicts(self.game_id, char_json):
            return False
        gaps = guide_gaps(self.game_id, char_json)
        if (self.game_id == "genshin" and str((char_json.get("character") or {}).get("name")).startswith("旅行者·")
                and {"skill_priority", "weapons", "artifacts", "full_team"}.intersection(gaps)):
            return False
        if (self.game_id == "hsr" and (char_json.get("character") or {}).get("path") == "记忆"
                and {"skill_priority", "materials"}.intersection(gaps)):
            return False
        if revision == 2:
            return True
        # 上次查不到的资料可能仅是解析限制。只让受影响的缺项提前复核一次。
        changed = ({"base_stats", "full_team", "materials"} if self.game_id == "genshin"
                   else {"build_stats", "skill_priority", "materials"})
        return changed.isdisjoint(gaps)

    def needs_recommendation_review(self, char_json: dict) -> bool:
        if needs_team_review(self.game_id, char_json):
            return True
        meta = char_json.get("meta") or {}
        _, weapon, gear = SECTIONS[self.game_id]
        skills, kit = char_json.get("skills") or {}, char_json.get(gear) or {}
        return not sourced(meta) and bool(
            meta.get("build_role") or skills.get("priority_text") or skills.get("rotation")
            or any(s.get("rank") or s.get("level_target") for s in rows(skills.get("priority")))
            or (char_json.get(weapon) or {}).get("items") or (char_json.get("teams") or {}).get("items")
            or any(kit.get(field) for field in ("sets", "main_stats", "sub_stats")))

    def prepare_render_context(self, render_ctx: dict, *, game_paths: GameRuntimePaths | None = None) -> dict:
        ctx = super().prepare_render_context(render_ctx, game_paths=game_paths)
        if not self.check_guide_readiness(ctx).ready:
            ctx.setdefault("meta", {})["guide_pending"] = True
        clean_cached_profile(self.game_id, ctx)
        if needs_team_review(self.game_id, ctx):
            ctx["teams"] = {}
        if not sourced(ctx.get("meta") or {}) and self.needs_recommendation_review(ctx):
            _, weapon, gear = SECTIONS[self.game_id]
            ctx["meta"].pop("build_role", None)
            for field in (weapon, gear, "teams"):
                ctx[field] = {}
            skills = ctx.get("skills") or {}
            skills["priority_text"] = ""
            skills.pop("rotation", None)
            for item in rows(skills.get("priority")):
                item.pop("rank", None)
                item.pop("level_target", None)
        partial = incomplete_groups(self.game_id, ctx)
        blocked = material_conflicts(self.game_id, ctx)
        ctx["material_groups"] = [(g, g.key in partial) for g in active_groups(self.game_id, ctx)
                                  if g.key not in blocked and (ctx.get("materials") or {}).get(g.key)]
        return ctx

    def sync_all(
        self, *, chars: list[str] | None = None, exact_char: bool = False, limit: int = 0, force: bool = False,
        fix_missing: bool = False, render_only: bool = False, min_delay: float = 1.5, max_delay: float = 3.0,
        data_dir: Path | str | None = None, proxy: str | None = None,
    ) -> dict:
        paths = get_runtime_paths(data_dir)
        gp = paths.for_game(self.game_id)
        gp.ensure_dirs()
        recover_game(gp)
        if render_only:
            if exact_char:
                raise ValueError("单人目录核验不能与离线重绘同时使用")
            return render_local_cards(chars, limit, data_dir=paths.data_dir, game_id=self.game_id,
                                      template_name=self.template_name)
        # 阶段二必须独立复核，不能沿用上一次命中时的开放状态。
        catalog = self.query_catalog(runtime_paths=paths, proxy=proxy)
        by_name = {entry.name: entry for entry in catalog}
        resolver = self.get_resolver(runtime_paths=paths)
        selected = select_sync_targets([{"name": e.name} for e in catalog], resolver, chars, exact_char=exact_char)
        if chars and not selected:
            raise ValueError("当前目录未能唯一匹配角色，请核对完整名称与形态")
        template_hash = get_template_hash(self.get_template_path())

        def files(name):
            stem = safe_filename(name)
            return gp.chars_dir / f"{stem}.json", gp.cards_dir / f"{stem}.png", gp.kb_docs_dir / f"{stem}.md"

        def complete(name):
            entry = by_name[name]
            return self.can_skip_sync(*files(name), entry_id=entry.entry_id, update_at=entry.update_at,
                                      template_hash=template_hash)

        selected, stats = self.filter_sync_targets(
            selected, paths, explicit=bool(chars), limit=limit, missing=(lambda name: not complete(name)) if fix_missing else None,
        )
        page = None
        failed_urls = set()
        env = create_jinja_env()
        with ExitStack() as stack:
            for pos, row in enumerate(selected):
                name = row["name"]
                if not force and not fix_missing and complete(name):
                    stats["skipped"] += 1
                    continue
                try:
                    self.check_card_delivery(name, paths)
                    jp, png, md = files(name)
                    card = assemble(self, by_name[name], catalog, gp, template_hash, proxy=proxy, failed_urls=failed_urls)
                    previous = read_local_profile(jp)
                    retain_material_checks(self.game_id, previous, card)
                    regressions = card_regressions(previous, card, game_id=self.game_id)
                    if regressions:
                        raise ValueError(f"保留旧卡，缺项或错配：{', '.join(regressions)}")
                    self.check_card_delivery(name, paths)
                    if page is None:
                        from playwright.sync_api import sync_playwright

                        engine = stack.enter_context(sync_playwright())
                        browser = engine.chromium.launch(headless=True)
                        stack.callback(browser.close)
                        page = browser.new_page(viewport={"width": 900, "height": 1200},
                                                device_scale_factor=2, offline=True)
                    size = render_and_commit_character(
                        page, env, card, knowledge_base(self.game_id, card), jp, md, png,
                        runtime_paths=gp, template_name=self.template_name, game_id=self.game_id, adapter=self,
                    )
                    print(f"[{self.game_id}] {name} -> {png.name} ({size[0]}x{size[1]})")
                    stats["updated"] += 1
                except CardDeliveryHeld as exc:
                    stats["failed" if chars else "skipped"] += 1
                    print(f"[SKIP] {exc}")
                except Exception as exc:
                    stats["failed"] += 1
                    print(f"[ERROR] {name}：{exc}")
                if pos + 1 < len(selected):
                    time.sleep(max(0, random.uniform(min_delay, max_delay)))
        return stats

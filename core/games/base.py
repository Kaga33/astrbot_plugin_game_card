"""多游戏一图流适配器抽象基类（零 AstrBot 依赖）。"""

from __future__ import annotations

import inspect
import json
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from ..aliases import AliasResolver, GENERIC_QUERY_STOPWORDS, MatchResult, normalize_key, safe_filename
from ..card_transaction import CardRecoveryError, card_guard, guard_directory
from ..catalog import CatalogCache, CatalogNames, SyncCooldown, catalog_names
from ..models import CatalogEntry, ReadinessResult, unique_catalog_entries
from ..paths import ALIASES_PATH, DEFAULT_GAME_ID, TEMPLATES_DIR, GameRuntimePaths, RuntimePaths, get_runtime_paths
from ..preview_state import Hold, PreviewCheck, PreviewState, pending_reviews, preview_lock, preview_state
from ..quality import evaluate_card_quality, has_profile_mismatch, is_name_index
from ..renderer import get_template_hash, prepare_portrait_assets_for_render, render_single_json
from ..sync_result import SyncSnapshot


class CardDeliveryHeld(RuntimeError):
    """本地公告证据未解除，保留原卡但暂缓发出。"""


@dataclass(frozen=True)
class CachedCardState:
    needs_render: bool = False
    needs_profile: bool = False
    mismatched: bool = False
    profile_checked_recently: bool = False
    review_recommendations: bool = False
    index_only: bool = False

    @property
    def repair_on_query(self) -> bool:
        return self.needs_profile and not self.mismatched and not self.profile_checked_recently


_LOCAL_RENDER_LOCK = threading.Lock()
_PROFILE_REPAIR_LOCK = threading.Lock()
_PROFILE_BACKOFF: dict[Path, float] = {}


def is_profile_query(name: str, resolver: AliasResolver | None = None) -> bool:
    """限制自动补档的触发词，仍须按同一游戏的完整姓名复核目录。"""
    if not name:
        return False
    if len(name) > 20:
        # 只放行本游戏别名表完整收录的长英文标识，不能靠去标点或模糊匹配绕过限制。
        if not resolver or len(name) > 64 or not name.isascii() or not name.replace("-", "").isalnum():
            return False
        canonical = resolver.exact.get(name) or resolver.lower.get(name.lower(), "")
        return is_profile_query(canonical)
    if normalize_key(name) in GENERIC_QUERY_STOPWORDS:
        return False
    return any(c.isalnum() for c in name) and not any(
        word in name for word in ("有没有", "怎么", "为什么", "什么", "哪里", "吗", "呢", "/", "\\", "..")
    )


class BaseGameAdapter(ABC):
    """声明式游戏适配器基类；新增游戏只需继承本类并置于 core/games/<game_id>/ 下。"""

    game_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    aliases: ClassVar[tuple[str, ...]] = ()
    template_name: ClassVar[str] = "card_ww.html"
    icon_filename: ClassVar[str] = ""
    default_theme_rgb: ClassVar[str] = "243, 210, 107"
    schema_version: ClassVar[int] = 2
    tracks_previews: ClassVar[bool] = False

    def get_aliases_paths(
        self,
        *,
        runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
    ) -> list[Path]:
        """返回别名路径列表（低->高优先级：i18n_terms 英文表 -> 内置 aliases.json -> 运行时 overrides 别名）。"""
        mod_file = inspect.getfile(type(self))
        adapter_dir = Path(mod_file).resolve().parent
        i18n_terms = adapter_dir / "i18n_terms.json"
        local_aliases = adapter_dir / "aliases.json"
        paths: list[Path] = []
        if i18n_terms.is_file():
            paths.append(i18n_terms)
        if self.game_id == DEFAULT_GAME_ID and ALIASES_PATH.is_file():
            paths.append(ALIASES_PATH)
        if local_aliases.is_file() and local_aliases not in paths:
            paths.append(local_aliases)

        if runtime_paths is not None:
            if isinstance(runtime_paths, GameRuntimePaths):
                rt_aliases = runtime_paths.overrides_dir / "aliases.json"
            else:
                rt_aliases = runtime_paths.overrides_dir / self.game_id / "aliases.json"
            if rt_aliases.is_file() and rt_aliases not in paths:
                paths.append(rt_aliases)
        return paths

    def get_resolver(
        self,
        *,
        runtime_paths: RuntimePaths | GameRuntimePaths | None = None,
    ) -> AliasResolver:
        """构造绑定当前游戏作用域别名表的 AliasResolver。"""
        return AliasResolver(self.get_aliases_paths(runtime_paths=runtime_paths))

    def get_template_path(self) -> Path:
        """返回当前游戏对应的 Jinja2 HTML 卡片模板路径。"""
        return TEMPLATES_DIR / self.template_name

    def needs_profile_update(self, char_json: dict[str, Any]) -> bool:
        """旧版资料确有缺口时由适配器标记，不能只因样式变化请求网络。"""
        return False

    def needs_recommendation_review(self, char_json: dict[str, Any]) -> bool:
        """旧版固定推荐即使补查失败也要尝试以可核实字段离线重绘。"""
        return False

    def needs_display_review(self, char_json: dict[str, Any]) -> bool:
        """存在可在离线重绘时修正或收起的误导性旧字段。"""
        return self.needs_recommendation_review(char_json)

    def profile_check_is_current(self, char_json: dict[str, Any]) -> bool:
        """仅当命中角色的内置资料发生变化时，允许跳过旧资料的补查冷却。"""
        return True

    def can_skip_sync(
        self, json_path: Path, png_path: Path, md_path: Path, *,
        entry_id: str | int | None, update_at: str | None, template_hash: str,
    ) -> bool:
        """只在同一目录条目、修订、结构与模板下复用完整产物。换 ID 不依赖修订时间变化。"""
        current_id = str(entry_id or "").strip()
        with guard_directory(png_path.parent):
            try:
                if not current_id or any(p.is_symlink() or not p.is_file() or not p.stat().st_size
                                         for p in (json_path, png_path, md_path)):
                    return False
                old = json.loads(json_path.read_text(encoding="utf-8"))
                if not isinstance(old, dict) or has_profile_mismatch(self.game_id, old, file_stem=json_path.stem):
                    return False
                meta = old.get("meta") or {}
                return bool(
                    (old.get("character") or {}).get("name") and not is_name_index(old)
                    and str(meta.get("entry_id") or "") == current_id
                    and meta.get("catalog_update_at") == update_at
                    and meta.get("template_hash") == template_hash
                    and meta.get("schema_version") == self.schema_version
                    and not self.needs_profile_update(old)
                    and not self.evaluate_quality(old)
                )
            except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
                return False

    def cached_card_state(self, game_paths: GameRuntimePaths, card_path: Path) -> CachedCardState:
        """只检查命中 PNG 的同名 JSON，绝不模糊匹配第二个角色或扫描全库。"""
        with card_guard(game_paths):
            path = game_paths.chars_dir / f"{card_path.stem}.json"
            try:
                if not path.is_file() or path.is_symlink() or path.resolve().parent != game_paths.chars_dir.resolve():
                    return CachedCardState()
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or not (data.get("character") or {}).get("name"):
                    return CachedCardState()
                if has_profile_mismatch(self.game_id, data, file_stem=path.stem):
                    return CachedCardState(needs_profile=True, mismatched=True)
                if is_name_index(data):
                    # 有旧图时只复用。缺图时按需补档，任何情况下都不能从姓名索引出图。
                    usable = not card_path.is_symlink() and card_path.is_file() and card_path.stat().st_size > 0
                    return CachedCardState(index_only=True, needs_profile=not usable)
                meta = data.get("meta") or {}
                checked = meta.get("profile_checked_at")
                review = self.needs_display_review(data)
                return CachedCardState(
                    needs_render=meta.get("template_hash") != get_template_hash(self.get_template_path()),
                    needs_profile=review or self.needs_profile_update(data),
                    review_recommendations=review,
                    profile_checked_recently=(
                        isinstance(checked, (int, float)) and 0 <= time.time() - checked < 4 * 3600
                        and not review and self.profile_check_is_current(data)
                    ),
                )
            except (OSError, ValueError, TypeError, AttributeError):
                # 只有 PNG、JSON 已损坏或模板暂不可读时，保留旧卡的可用性。
                return CachedCardState()

    @contextmanager
    def delivery_guard(self, paths: RuntimePaths) -> Iterator[None]:
        """用统一锁序读取本地档案和预告，仅保护短时复核及本地文件提交。"""
        with card_guard(paths.for_game(self.game_id)), (
            preview_lock(paths, self.game_id) if self.tracks_previews else nullcontext()
        ):
            yield

    def load_card_image(
        self, gp: GameRuntimePaths, png: Path, *, source_version: tuple[str, str] | None = None,
    ) -> bytes:
        """在同一快照里复核身份、待发目录版本和图像，宿主可在解锁后异步发送。"""
        paths = RuntimePaths.from_data_dir(gp.root_data_dir)
        with self.delivery_guard(paths):
            if (gp.game_id != self.game_id or png.parent != gp.cards_dir or png.suffix != ".png"
                    or png.is_symlink() or png.resolve().parent != gp.cards_dir):
                raise ValueError("卡片文件不属于当前游戏")
            self.check_card_delivery(png.stem, paths)
            if self.cached_card_state(gp, png).mismatched:
                raise ValueError("角色资料与卡片不符")
            if source_version is not None:
                snapshot, data = SyncSnapshot.read(gp, png.stem)
                if not data or (snapshot.catalog, snapshot.fetched) != source_version:
                    raise CardRecoveryError("待发卡片资料已更新，等待下一轮复核")
            image = png.read_bytes()
            if not image:
                raise FileNotFoundError("卡片文件为空")
            return image

    def render_cached_stem(
        self, gp: GameRuntimePaths, stem: str, *, force: bool = False,
    ) -> Path:
        """对已经消歧的同名文件操作。绝不再走别名解析、前缀匹配或网络。"""
        if not stem or stem.startswith(".") or stem != safe_filename(stem) or gp.game_id != self.game_id:
            raise ValueError("本地角色文件名或游戏不匹配")
        if self.tracks_previews:
            self.check_card_delivery(stem, RuntimePaths.from_data_dir(gp.root_data_dir))
        jp = gp.chars_dir / f"{stem}.json"
        target = gp.cards_dir / f"{stem}.png"
        with _LOCAL_RENDER_LOCK:
            state = self.cached_card_state(gp, target)
            if not jp.is_file() or jp.is_symlink() or target.is_symlink():
                raise FileNotFoundError("本地角色文件不可用")
            if state.mismatched:
                raise ValueError(f"「{stem}」的本地资料与角色不符，请单独同步该角色。")
            if state.index_only:
                if not force and not state.needs_profile:
                    return target
                raise FileNotFoundError(f"「{stem}」仅有姓名索引，无法离线重绘，请先同步该角色。")
            if force or state.needs_render or not target.is_file() or not target.stat().st_size:
                render_single_json(
                    jp, target, data_dir=gp.root_data_dir, game_id=self.game_id, template_name=self.template_name,
                )
            return target

    def _match_catalog(
        self, paths: RuntimePaths, proxy: str | None, cache: CatalogCache | None,
        match: Callable[[CatalogNames], MatchResult],
    ) -> MatchResult:
        def probe() -> CatalogNames:
            return catalog_names(self.query_catalog(runtime_paths=paths, proxy=proxy))

        if cache is None:
            return match(probe())
        return cache.lookup((paths.data_dir, self.game_id, proxy), probe, match)

    def _repair_cached_profile(
        self, paths: RuntimePaths, png: Path, *, proxy: str | None, gate: Callable[[], bool] | None,
        catalog_cache: CatalogCache | None,
    ) -> CachedCardState:
        """CLI/API 仅在明确允许联网时进入。用目录全名锁定一个已存在的本地角色。"""
        gp = paths.for_game(self.game_id)

        def exact(catalog: CatalogNames) -> MatchResult:
            names = [n for n in catalog[0] if safe_filename(n).casefold() == png.stem.casefold()]
            return MatchResult(names[0] if len(names) == 1 else None)

        if _PROFILE_BACKOFF.get(png, 0) > time.monotonic():
            return self.cached_card_state(gp, png)
        try:
            target = self._match_catalog(paths, proxy, catalog_cache, exact).canonical
        except CardDeliveryHeld:
            raise
        except Exception:
            target = None
        self.check_card_delivery(png.stem, paths)
        with _PROFILE_REPAIR_LOCK:
            state = self.cached_card_state(gp, png)
            now = time.monotonic()
            if not state.repair_on_query or _PROFILE_BACKOFF.get(png, 0) > now:
                return state
            if target and gate is not None and not gate():
                return state
            for key in [k for k, due in _PROFILE_BACKOFF.items() if due <= now]:
                _PROFILE_BACKOFF.pop(key, None)
            try:
                if target:
                    self.sync_all(chars=[target], data_dir=gp.root_data_dir, proxy=proxy)
            except CardDeliveryHeld:
                raise
            except Exception:
                # 可用的旧 PNG 不能因探测失败或上游临时不可用变成接口错误。
                pass
            self.check_card_delivery(png.stem, paths)
            current = self.cached_card_state(gp, png)
            if current.repair_on_query:
                _PROFILE_BACKOFF[png] = time.monotonic() + 300
            return current

    def ensure_character_card(
        self,
        raw_name: str,
        *,
        force_render: bool = False,
        force_sync: bool = False,
        allow_online_sync: bool = True,
        data_dir: Path | str | None = None,
        proxy: str | None = None,
        profile_gate: Callable[[], bool] | None = None,
        catalog_cache: CatalogCache | None = None,
        sync_gate: Callable[[str], int] | None = None,
    ) -> tuple[str, Path]:
        """CLI/API 通用查卡。资料缺项才尝试补档，单纯换版仅离线重绘。"""
        paths = get_runtime_paths(data_dir)
        gp = paths.for_game(self.game_id)
        resolver = self.get_resolver(runtime_paths=paths)
        name, hit, ambiguous = resolver.resolve_card_match(
            raw_name, cards_dir=gp.cards_dir, allow_prefix=True, allow_substring=True,
            fallback_chars_dir=gp.chars_dir,
        )
        if not name:
            raise ValueError("角色名不能为空")
        if ambiguous:
            raise ValueError(f"匹配到多个相似角色：{'、'.join(ambiguous)}，请补充更完整的角色名。")
        if force_sync and not allow_online_sync:
            raise PermissionError("当前未允许在线抓取同步")
        if (hit is not None and not force_sync and allow_online_sync and not force_render
                and self.is_catalog_preview(hit.stem, paths) and is_profile_query(raw_name, resolver)):
            # 有旧图时也要允许复核已知预告。失败仍使用本地限制，不能降级发送旧图。
            try:
                self._match_catalog(paths, proxy, catalog_cache, lambda catalog: resolver.match_candidates(
                    hit.stem, catalog[0], en_names=catalog[1], allow_prefix=False, allow_substring=False,
                ))
            except Exception:
                self.check_card_delivery(hit.stem, paths)
                raise
        if hit is not None and not force_sync:
            self.check_card_delivery(hit.stem, paths)

        if ((force_sync or hit is None) and allow_online_sync and (force_sync or not force_render)
                and is_profile_query(raw_name, resolver)):
            def resolve(catalog: CatalogNames) -> MatchResult:
                return resolver.match_candidates(raw_name, catalog[0], en_names=catalog[1],
                                                 allow_prefix=True, allow_substring=True)

            try:
                match = self._match_catalog(paths, proxy, catalog_cache, resolve)
            except Exception:
                # 联网失败时按已消歧的本地全名或明确别名复核。不猜前缀，不吞掉其他探测错误。
                if self.tracks_previews:
                    self.check_card_delivery(hit.stem if hit else name, paths)
                raise
            if match.ambiguous:
                raise ValueError(f"目录中匹配到多个相似角色：{'、'.join(match.ambiguous)}")
            if match.canonical:
                name = match.canonical
                stem = safe_filename(name)
                if not stem or stem.startswith(".") or (hit and hit.stem.casefold() != stem.casefold()):
                    raise ValueError("目录无法唯一确认目标角色")
                self.check_card_delivery(stem, paths)
                png = gp.cards_dir / f"{stem}.png"
                with _PROFILE_REPAIR_LOCK:
                    previous, existing = SyncSnapshot.read(gp, name)
                    # 目录英文名或并发请求可能命中现有资料。只复核同名文件，继续走补档和换版。
                    if not force_sync and (existing or (previous.png_revision and previous.png_revision[1])):
                        hit = png
                    else:
                        self.check_card_delivery(stem, paths)
                        if sync_gate and (seconds := sync_gate(stem)):
                            raise SyncCooldown(seconds)
                        try:
                            stats = self.sync_all(chars=[name], force=force_sync, data_dir=paths.data_dir, proxy=proxy)
                        except Exception:
                            self.check_card_delivery(stem, paths)
                            raise
                        current, data = SyncSnapshot.read(gp, name)
                        self.check_card_delivery(stem, paths)
                        if ((isinstance(stats, dict) and (stats.get("failed") or stats.get("total") == 0))
                                or not data or is_name_index(data) or not current.refreshed(previous)):
                            raise RuntimeError(f"「{name}」未能完成同步，已保留原缓存。")
                        return name, png

        if not force_sync and hit is not None:
            png = gp.cards_dir / f"{hit.stem}.png"
            state = self.cached_card_state(gp, png)
            attempted = (state.repair_on_query and allow_online_sync and not force_render
                         and is_profile_query(raw_name, resolver) and not png.is_symlink())
            if attempted:
                def can_repair() -> bool:
                    return (profile_gate is None or profile_gate()) and (sync_gate is None or not sync_gate(png.stem))

                state = self._repair_cached_profile(paths, png, proxy=proxy, gate=can_repair,
                                                    catalog_cache=catalog_cache)
            if state.mismatched:
                raise ValueError(f"「{name}」的本地资料与角色不符，请单独同步该角色。")
            self.check_card_delivery(png.stem, paths)
            has_png = png.is_file() and not png.is_symlink() and png.stat().st_size > 0
            if has_png and not force_render and (not state.needs_render or (
                    attempted and state.needs_profile and not state.review_recommendations)):
                return name, png
            try:
                return name, self.render_cached_stem(gp, hit.stem, force=force_render)
            except CardDeliveryHeld:
                raise
            except Exception:
                if (force_render or not has_png or not png.is_file() or not png.stat().st_size
                        or self.cached_card_state(gp, png).mismatched):
                    raise
                return name, png
        self.check_card_delivery(name, paths)
        raise FileNotFoundError(f"未找到角色「{raw_name}」（归一化：{name}）的可用资料或卡片，请先同步该角色。")

    def prepare_render_context(
        self,
        render_ctx: dict[str, Any],
        *,
        game_paths: GameRuntimePaths | None = None,
    ) -> dict[str, Any]:
        """渲染前的模板上下文注入钩子（默认净化立绘留白与抑制同图重影，由各游戏按需扩展）。"""
        allowed_roots = (game_paths.data_dir,) if game_paths is not None else ()
        prepare_portrait_assets_for_render(render_ctx, allowed_roots=allowed_roots)
        return render_ctx

    def probe_catalog_for_runtime(
        self, *, runtime_paths: RuntimePaths, proxy: str | None = None,
    ) -> list[CatalogEntry]:
        """按当前实例读取目录。没有持久化目录来源的适配器仍沿用纯 HTTP 探测。"""
        return self.probe_catalog(proxy=proxy)

    def query_catalog(
        self, *, runtime_paths: RuntimePaths, proxy: str | None = None,
    ) -> list[CatalogEntry]:
        """查名与在线图鉴保留预告条目，先记录开放状态，再把姓名交给匹配器。"""
        check = (PreviewCheck(runtime_paths, self.game_id, review_schedule=getattr(self, "review_schedule", None))
                 if self.tracks_previews else None)
        entries = unique_catalog_entries(self.probe_catalog_for_runtime(runtime_paths=runtime_paths, proxy=proxy))
        if not check or not entries:
            return entries
        return self._review_catalog(check, entries, proxy=proxy)

    def _review_catalog(
        self, check: PreviewCheck, entries: list[CatalogEntry], *, proxy: str | None = None,
        **review_options: Any,
    ) -> list[CatalogEntry]:
        """查名与实际同步分别使用各自刚读到的目录，先持久化预告，再读取角色详情。"""
        now = datetime.now().astimezone()
        review = getattr(self, "probe_previews", None)
        unresolved = []
        if review:
            pending = [e for e in entries if e.is_preview is None and e.raw]
            if pending:
                pending = check.review_order(pending)
                held = check.observed_ids(pending)
                states = review(pending, now=now, proxy=proxy, held=held, **review_options)
                unresolved = pending_reviews(pending, states, held, getattr(self, "unrelated_preview_marker", None))
                entries = [replace(e, is_preview=states[e.entry_id]) if e.entry_id in states else e for e in entries]
        return check.publish(entries, now, query=True, pending=unresolved)

    def filter_sync_targets(
        self, targets: list[dict], paths: RuntimePaths, *, explicit: bool, limit: int,
        missing: Callable[[str], bool] | None = None,
    ) -> tuple[list[dict], dict[str, int]]:
        """先检查预告，再检查缺项。自动批次的预告不占名额，明确指定的目标要报告失败。"""
        stats = {"total": 0, "updated": 0, "skipped": 0, "failed": 0}
        allowed = []
        for target in targets:
            if limit > 0 and (stats["total"] if explicit else len(allowed)) >= limit:
                break
            name = target["name"]
            try:
                self.check_card_delivery(name, paths)
            except CardDeliveryHeld as exc:
                if explicit and len(targets) == 1:
                    raise
                stats["failed" if explicit else "skipped"] += 1
                print(f"[SKIP] {exc}")
            else:
                if missing and not missing(name):
                    continue
                allowed.append(target)
            stats["total"] += 1
        return allowed, stats

    @abstractmethod
    def probe_catalog(
        self,
        *,
        proxy: str | None = None,
        timeout: float = 15.0,
    ) -> list[CatalogEntry]:
        """阶段一：纯 HTTP 轻量探测角色目录清单（严禁启动 Playwright，零 Token）。"""

    @abstractmethod
    def sync_all(
        self,
        *,
        chars: list[str] | None = None,
        exact_char: bool = False,
        limit: int = 0,
        force: bool = False,
        fix_missing: bool = False,
        render_only: bool = False,
        min_delay: float = 1.5,
        max_delay: float = 3.0,
        data_dir: Path | str | None = None,
        proxy: str | None = None,
    ) -> dict[str, Any]:
        """阶段二：按需抓取并渲染指定或全部角色卡片与 KB 文档。"""

    @abstractmethod
    def check_guide_readiness(self, char_json: dict[str, Any]) -> ReadinessResult:
        """攻略就绪门控：判断角色攻略核心字段是否齐备，可用于自动推送。"""

    def block_incomplete_push(self, char_json: dict[str, Any]) -> bool:
        """在宽松模式和重启恢复中同样生效。"""
        return bool((char_json.get("meta") or {}).get("guide_pending"))

    def _preview_state(self, runtime_paths: RuntimePaths) -> PreviewState | None:
        if not self.tracks_previews:
            return None
        try:
            return preview_state(runtime_paths, self.game_id)
        except (OSError, ValueError, RuntimeError) as exc:
            raise CardDeliveryHeld("无法核对预告记录，已暂停发送。请重新查询在线图鉴。") from exc

    def catalog_holds(self, runtime_paths: RuntimePaths) -> Mapping[str, Hold] | None:
        state = self._preview_state(runtime_paths)
        return state.holds if state else None

    def catalog_hold(self, name: str, runtime_paths: RuntimePaths) -> Hold | None:
        state = self._preview_state(runtime_paths)
        return state.hold(normalize_key(name)) if state else None

    def is_catalog_preview(self, name: str, runtime_paths: RuntimePaths) -> bool:
        return self.catalog_hold(name, runtime_paths) is not None

    def allows_card_delivery(self, name: str, runtime_paths: RuntimePaths) -> bool:
        """发送前只读复核本地已知的改期等限制，不发起网络请求。"""
        return not self.is_catalog_preview(name, runtime_paths)

    def check_card_delivery(self, name: str, runtime_paths: RuntimePaths) -> None:
        if not self.allows_card_delivery(name, runtime_paths):
            if hold := self.catalog_hold(name, runtime_paths):
                raise CardDeliveryHeld(hold.message(name))
            raise CardDeliveryHeld(f"「{name}」的开放时间有调整，等待官方公告复核后再提供卡片。")

    def evaluate_quality(self, char_json: dict[str, Any]) -> list[str]:
        """统一卡片质量校验钩子：检测英文泄漏、降级标记与关键信息缺失。"""
        return evaluate_card_quality(self.game_id, char_json)

"""角色名称归一化、多游戏作用域多级智能别名匹配与本地卡片/JSON 文件定位。"""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .card_transaction import CardRecoveryError, game_for_directory, guard_directory
from .paths import (
    ALIASES_PATH,
    DEFAULT_GAME_ID,
    RuntimePaths,
    get_runtime_paths,
)

GENERIC_QUERY_STOPWORDS = frozenset(
    {
        "角色",
        "干员",
        "代理人",
        "共鸣者",
        "攻略",
        "一图流",
        "新角色",
        "全角色",
        "卡片",
        "图鉴",
        "面板",
        "配队",
        "推荐",
    }
)


def normalize_key(text: str) -> str:
    """去除空白、间隔号、常见符号与书名号后转小写，用于模糊匹配。"""
    return re.sub(r"[\s·•\-_.「」『』【】\[\]()（）]+", "", str(text or "")).lower()


_WIN_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def safe_filename(name: str) -> str:
    """将角色名清洗为安全的文件名（不含路径分隔符、Windows 保留名或非法字符）。"""
    cleaned = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', "_", str(name or "")).strip(". ")
    if not cleaned:
        return ""
    stem = cleaned.split(".", 1)[0].rstrip().upper()
    if stem in _WIN_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def extract_auto_aliases(canonical_name: str, en_name: str = "") -> list[str]:
    """从标准角色名与英文名自动派生分段简称与英文检索键（零人工维护）。"""
    aliases: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        cleaned = re.sub(r"[「」『』【】]+", "", str(tok or "")).strip()
        nk = normalize_key(cleaned)
        if not nk or nk in seen:
            return
        if re.search(r"[\u4e00-\u9fff]", cleaned):
            if len(nk) < 2:
                return
        elif len(nk) < 3:
            return
        seen.add(nk)
        aliases.append(cleaned)

    raw_cn = str(canonical_name or "").strip()
    if raw_cn:
        # 仅按复名分隔符（· / • / &）拆分，不按 '-' 拆分以防漂泊者形态歧义
        for seg in re.split(r"[·•&]+", raw_cn):
            _add(seg)
        # 主角只写元素或命途时，两个性别同为候选，仍由 L2 统一消歧。
        if form := re.fullmatch(r"(旅行者|开拓者)·([\u4e00-\u9fff]{1,4})（[男女]）", raw_cn):
            _add(form[1] + "·" + form[2])
            _add(form[2] + form[1])
            _add(form[2] + "主")
        stripped = re.sub(r"[「」『』【】]+", "", raw_cn).strip()
        if stripped and stripped != raw_cn:
            _add(stripped)

    raw_en = str(en_name or "").strip()
    if raw_en:
        _add(raw_en)
        for tok in re.split(r"[^a-zA-Z0-9]+", raw_en):
            if len(tok) >= 3:
                _add(tok)

    return aliases


def _is_prefix_or_substr_eligible(query: str) -> bool:
    """校验前缀/子串匹配门控：过滤通用停用词，要求中文>=2字或纯ASCII>=3字符。"""
    raw = (query or "").strip()
    norm_q = normalize_key(raw)
    if not norm_q:
        return False
    if raw in GENERIC_QUERY_STOPWORDS or norm_q in GENERIC_QUERY_STOPWORDS:
        return False
    if re.search(r"[\u4e00-\u9fff]", norm_q):
        return len(norm_q) >= 2
    return len(norm_q) >= 3


_Revision = tuple[int, int, int, int]


def _name_revision(path: Path) -> _Revision | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or not info.st_size:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=4096)
def _english_name(path: Path, revision: _Revision) -> str:
    """只缓存单个文件版本的英文名，跨 HTTP 请求复用，损坏档案不影响其他候选。"""
    from .quality import has_profile_mismatch

    with guard_directory(path.parent):
        if _name_revision(path) != revision:
            raise CardRecoveryError("英文名索引更新期间档案已变动，请重试")
        try:
            with path.open(encoding="utf-8") as stream:
                data = json.load(stream)
            gp = game_for_directory(path.parent)
            if has_profile_mismatch(gp.game_id if gp else "", data, file_stem=path.stem):
                return ""
        except (ValueError, TypeError, RecursionError):
            return ""
    character = data.get("character")
    if not isinstance(character, dict) or not isinstance(character.get("name"), str) or not character["name"].strip():
        return ""
    name = character.get("en_name")
    return name.strip() if isinstance(name, str) else ""


def _indexed_names(revisions: Mapping[Path, _Revision]) -> dict[str, str]:
    names = {}
    for path, revision in revisions.items():
        # 暂时无法读取时禁止把原本精确命中的名字指向另一个前缀候选。
        name = _english_name(path, revision)
        if name:
            names[path.stem] = name
    return names


def _is_public_file(path: Path, suffix: str) -> bool:
    """只允许完整落盘的同目录普通文件。渲染中的隐藏临时图不能参与前缀匹配。"""
    if path.name.startswith(".") or path.suffix.lower() != suffix:
        return False
    try:
        return not path.is_symlink() and path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


@dataclass(frozen=True)
class MatchResult:
    """多级智能角色匹配结果。"""

    canonical: str | None
    ambiguous: list[str] = field(default_factory=list)
    match_tier: str = ""


class AliasResolver:
    """基于 aliases.json 的角色外号/简称归一化解析器（支持多文件合并与多级智能匹配）。"""

    def __init__(self, aliases_path: Path | Sequence[Path] | None = ALIASES_PATH):
        if aliases_path is None:
            self.aliases_paths: list[Path] = []
        elif isinstance(aliases_path, (str, Path)):
            self.aliases_paths = [Path(aliases_path)]
        else:
            self.aliases_paths = [Path(p) for p in aliases_path if p]
        self.aliases_path: Path = self.aliases_paths[0] if self.aliases_paths else ALIASES_PATH
        self.exact: dict[str, str] = {}
        self.lower: dict[str, str] = {}
        self.norm: dict[str, str] = {}
        self.reload()

    def reload(self) -> int:
        """重新从磁盘加载别名映射表，返回加载的条目数量。"""
        self.exact.clear()
        self.lower.clear()
        self.norm.clear()
        for path in self.aliases_paths:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if path.name == "i18n_terms.json" and isinstance(data.get("character_overrides"), dict):
                entries = data["character_overrides"]
            else:
                entries = data
            for alias, canonical in entries.items():
                a = str(alias).strip()
                c = str(canonical).strip()
                if a and c:
                    self.exact[a] = c
                    self.lower[a.lower()] = c
                    self.norm[normalize_key(a)] = c
        return len(self.exact)

    def resolve_name(self, raw_name: str) -> str:
        """将外号或简称映射为标准角色名；未命中别名时原样返回。"""
        query = (raw_name or "").strip()
        if not query:
            return ""
        return (
            self.exact.get(query)
            or self.lower.get(query.lower())
            or self.norm.get(normalize_key(query))
            or query
        )

    def match_candidates(
        self,
        raw_name: str,
        candidates: Sequence[str],
        *,
        en_names: Mapping[str, str] | None = None,
        allow_prefix: bool = True,
        allow_substring: bool = False,
    ) -> MatchResult:
        """按 L1精确 -> L2自动派生分段/英文名 -> L3唯一前缀 -> L4唯一包含 执行多级匹配。"""
        query = (raw_name or "").strip()
        if not query or not candidates:
            return MatchResult(None)

        dedup_cands: list[str] = []
        cand_by_norm: dict[str, str] = {}
        for c in candidates:
            cs = str(c or "").strip()
            if not cs:
                continue
            nc = normalize_key(cs)
            if nc and nc not in cand_by_norm:
                cand_by_norm[nc] = cs
                dedup_cands.append(cs)

        if not dedup_cands:
            return MatchResult(None)

        resolved = self.resolve_name(query)
        norm_query = normalize_key(query)
        norm_resolved = normalize_key(resolved)

        if not norm_query or not norm_resolved:
            return MatchResult(None)

        # L1: 精确别名或归一化全等命中
        if norm_resolved and norm_resolved in cand_by_norm:
            return MatchResult(cand_by_norm[norm_resolved], match_tier="L1")
        if norm_query and norm_query in cand_by_norm:
            return MatchResult(cand_by_norm[norm_query], match_tier="L1")

        # L2: 自动派生分段名 / 英文名全等命中
        auto_cache: dict[str, list[str]] = {}

        def _get_auto(cand: str) -> list[str]:
            if cand not in auto_cache:
                en = (en_names or {}).get(cand, "")
                auto_cache[cand] = extract_auto_aliases(cand, en)
            return auto_cache[cand]

        l2_hits: list[str] = []
        for cand in dedup_cands:
            auto_norms = {normalize_key(a) for a in _get_auto(cand)}
            if (norm_query and norm_query in auto_norms) or (norm_resolved and norm_resolved in auto_norms):
                l2_hits.append(cand)
        if len(l2_hits) == 1:
            return MatchResult(l2_hits[0], match_tier="L2")
        if len(l2_hits) > 1:
            return MatchResult(None, ambiguous=l2_hits, match_tier="L2")

        if not _is_prefix_or_substr_eligible(query):
            return MatchResult(None)

        # L3: 唯一前缀匹配（中文>=2字 / 英文>=3字母）
        if allow_prefix and norm_query:
            l3_hits: list[str] = []
            for cand in dedup_cands:
                keys = [normalize_key(cand), *(normalize_key(a) for a in _get_auto(cand))]
                if any(k.startswith(norm_query) for k in keys if k):
                    l3_hits.append(cand)
            if len(l3_hits) == 1:
                return MatchResult(l3_hits[0], match_tier="L3")
            if len(l3_hits) > 1:
                return MatchResult(None, ambiguous=l3_hits, match_tier="L3")

        # L4: 唯一包含匹配（仅限显式指令）
        if allow_substring and norm_query:
            l4_hits: list[str] = []
            for cand in dedup_cands:
                keys = [normalize_key(cand), *(normalize_key(a) for a in _get_auto(cand))]
                if any(norm_query in k for k in keys if k):
                    l4_hits.append(cand)
            if len(l4_hits) == 1:
                return MatchResult(l4_hits[0], match_tier="L4")
            if len(l4_hits) > 1:
                return MatchResult(None, ambiguous=l4_hits, match_tier="L4")

        return MatchResult(None)

    def _resolve_in_dir(
        self,
        raw_name: str,
        target_dir: Path,
        suffix: str,
        *,
        allow_prefix: bool = True,
        allow_substring: bool = False,
        fallback_chars_dir: Path | None = None,
    ) -> tuple[str, Path | None, list[str], str]:
        query = (raw_name or "").strip()
        if not query or any(ch in query for ch in ("/", "\\", "..")):
            return query, None, [], ""

        canonical = self.resolve_name(query)
        base_dir = Path(target_dir).resolve()
        safe_name = safe_filename(canonical)
        if not safe_name:
            return canonical, None, [], ""

        locations = [(base_dir, suffix)]
        if fallback_chars_dir is not None:
            locations.append((Path(fallback_chars_dir).resolve(), ".json"))
        revisions: dict[Path, _Revision] = {}
        with guard_directory(target_dir):
            for directory, ext in locations:
                candidate = directory / f"{safe_name}{ext}"
                if _is_public_file(candidate, ext):
                    return canonical, candidate, [], "L1"

            file_by_stem: dict[str, Path] = {}
            for directory, ext in locations:
                if not directory.is_dir():
                    continue
                for p in sorted(directory.iterdir()):
                    if _is_public_file(p, ext):
                        file_by_stem.setdefault(p.stem, p)

            if not file_by_stem:
                return canonical, None, [], ""

            # 同一份目录快照只取文件名和修订。英文名按变更逐份补索引，不长时间占用整库锁。
            if re.search(r"[A-Za-z]", query):
                chars = base_dir if suffix == ".json" else fallback_chars_dir
                if chars is None and base_dir.name == "cards":
                    chars = base_dir.parent / "chars"
                if chars is not None:
                    chars = Path(chars).absolute()
                    for stem in file_by_stem:
                        path = chars / f"{stem}.json"
                        if rev := _name_revision(path):
                            revisions[path] = rev

        en_names = _indexed_names(revisions)
        if revisions:
            with guard_directory(target_dir):
                if any(_name_revision(path) != rev for path, rev in revisions.items()):
                    raise CardRecoveryError("英文名索引更新期间档案已变动，请重试")
        match_res = self.match_candidates(
            query,
            list(file_by_stem),
            en_names=en_names,
            allow_prefix=allow_prefix,
            allow_substring=allow_substring,
        )
        if match_res.canonical and match_res.canonical in file_by_stem:
            return match_res.canonical, file_by_stem[match_res.canonical], [], match_res.match_tier
        return canonical, None, match_res.ambiguous, match_res.match_tier

    def resolve_card_match(
        self,
        raw_name: str,
        cards_dir: Path | None = None,
        *,
        allow_prefix: bool = True,
        allow_substring: bool = False,
        fallback_chars_dir: Path | None = None,
    ) -> tuple[str, Path | None, list[str]]:
        """默认只匹配 PNG。提供资料目录时合并候选，让同名 JSON 优先于模糊 PNG。"""
        target_dir = Path(cards_dir) if cards_dir is not None else get_runtime_paths().cards_dir
        return self._resolve_in_dir(
            raw_name,
            target_dir,
            ".png",
            fallback_chars_dir=fallback_chars_dir,
            allow_prefix=allow_prefix,
            allow_substring=allow_substring,
        )[:3]

    def resolve_card_path(
        self,
        raw_name: str,
        cards_dir: Path | None = None,
    ) -> tuple[str, Path | None]:
        """定位已渲染的本地 PNG 卡片文件路径。"""
        canonical, path, _ = self.resolve_card_match(raw_name, cards_dir=cards_dir)
        return canonical, path

    def resolve_json_match(
        self,
        raw_name: str,
        data_chars_dir: Path | None = None,
        *,
        allow_prefix: bool = True,
        allow_substring: bool = False,
    ) -> tuple[str, Path | None, list[str]]:
        """定位已抓取本地角色 JSON，返回 (标准名, 文件路径或None, 歧义候选列表)。"""
        target_dir = Path(data_chars_dir) if data_chars_dir is not None else get_runtime_paths().chars_dir
        return self._resolve_in_dir(
            raw_name,
            target_dir,
            ".json",
            allow_prefix=allow_prefix,
            allow_substring=allow_substring,
        )[:3]

    def resolve_json_path(
        self,
        raw_name: str,
        data_chars_dir: Path | None = None,
    ) -> tuple[str, Path | None]:
        """定位已抓取的本地角色结构化 JSON 文件路径。"""
        canonical, path, _ = self.resolve_json_match(raw_name, data_chars_dir=data_chars_dir)
        return canonical, path

    @staticmethod
    def list_available_cards(cards_dir: Path | None = None) -> list[str]:
        """列出所有本地已渲染的卡片角色名。"""
        d = Path(cards_dir) if cards_dir is not None else get_runtime_paths().cards_dir
        if not d.is_dir():
            return []
        with guard_directory(d):
            return sorted(p.stem for p in d.glob("*.png") if _is_public_file(p, ".png"))

    @staticmethod
    def list_available_chars(data_chars_dir: Path | None = None) -> list[str]:
        """列出所有本地已同步的角色 JSON 名称。"""
        d = Path(data_chars_dir) if data_chars_dir is not None else get_runtime_paths().chars_dir
        if not d.is_dir():
            return []
        with guard_directory(d):
            return sorted(p.stem for p in d.glob("*.json") if _is_public_file(p, ".json"))


class CatalogAliasResolver(AliasResolver):
    """具有完整别名清单的游戏，可用已知全名排除局部缓存中的形态误命中。"""

    def match_candidates(self, raw_name: str, candidates: Sequence[str], **options) -> MatchResult:
        hit = super().match_candidates(raw_name, candidates, **options)
        if hit.match_tier in ("", "L1"):
            return hit
        # 本地只有饮月时不能把“丹恒”解析为饮月。已知名称只作排除依据，
        # 不得凭别名表虚构目录命中、已开放或本地文件。
        known = list(dict.fromkeys(self.exact.values()))
        checked = super().match_candidates(raw_name, [*candidates, *known], **options)
        if checked.canonical != hit.canonical or set(checked.ambiguous) != set(hit.ambiguous):
            return MatchResult(None)
        return hit


def select_sync_targets(catalog: list[dict], resolver: AliasResolver, chars: Sequence[str] | None,
                        *, exact_char: bool = False) -> list[dict]:
    """手动单人更新已由目录核名，子进程不再模糊匹配。普通同步保留原有别名和前缀。"""
    if exact_char:
        if not chars or len(chars) != 1 or not normalize_key(chars[0]):
            raise ValueError("单人同步必须使用一个完整角色名")
        name = chars[0]
        matches = [row for row in catalog if normalize_key(row.get("name", "")) == normalize_key(name)]
        if len(matches) != 1 or matches[0].get("name") != name:
            raise ValueError("当前目录无法唯一确认目标角色，已取消单人同步")
        return matches
    if not chars:
        return catalog
    names = [str(row["name"]) for row in catalog if row.get("name")]
    matched: set[str] = set()
    for raw in chars:
        if not raw or not raw.strip():
            continue
        result = resolver.match_candidates(raw, names, allow_prefix=True, allow_substring=False)
        if result.canonical:
            matched.add(normalize_key(result.canonical))
        else:
            matched.add(normalize_key(raw))
            matched.add(normalize_key(resolver.resolve_name(raw)))
    return [row for row in catalog if normalize_key(row.get("name", "")) in matched]


class MultiGameAliasResolver:
    """按 game_id 隔离作用域的多游戏别名与本地卡片解析器。"""

    def __init__(self, resolvers: dict[str, AliasResolver] | None = None):
        self._resolvers: dict[str, AliasResolver] = dict(resolvers or {})

    @classmethod
    def from_adapters(
        cls,
        adapters: Sequence,
        *,
        runtime_paths: RuntimePaths | None = None,
    ) -> MultiGameAliasResolver:
        """基于已注册游戏适配器构建分游戏作用域的解析器集合。"""
        mapping: dict[str, AliasResolver] = {}
        for adapter in adapters:
            try:
                mapping[adapter.game_id] = adapter.get_resolver(runtime_paths=runtime_paths)
            except TypeError:
                mapping[adapter.game_id] = adapter.get_resolver()
        return cls(mapping)

    def get_resolver(self, game_id: str) -> AliasResolver:
        gid = (game_id or DEFAULT_GAME_ID).strip() or DEFAULT_GAME_ID
        if gid not in self._resolvers:
            fallback = [ALIASES_PATH] if gid == DEFAULT_GAME_ID else []
            self._resolvers[gid] = AliasResolver(fallback)
        return self._resolvers[gid]

    def reload_all(self) -> dict[str, int]:
        """重载全部游戏别名表并返回各游戏加载条目数。"""
        return {gid: res.reload() for gid, res in self._resolvers.items()}

    def resolve_name(self, game_id: str, raw_name: str) -> str:
        return self.get_resolver(game_id).resolve_name(raw_name)

    def resolve_card_match(
        self,
        game_id: str,
        raw_name: str,
        runtime_paths: RuntimePaths | None = None,
        *,
        allow_prefix: bool = True,
        allow_substring: bool = False,
        include_json: bool = False,
    ) -> tuple[str, Path | None, list[str]]:
        paths = runtime_paths or get_runtime_paths()
        game_paths = paths.for_game(game_id)
        return self.get_resolver(game_id).resolve_card_match(
            raw_name,
            game_paths.cards_dir,
            fallback_chars_dir=game_paths.chars_dir if include_json else None,
            allow_prefix=allow_prefix,
            allow_substring=allow_substring,
        )

    def resolve_card_path(
        self,
        game_id: str,
        raw_name: str,
        runtime_paths: RuntimePaths | None = None,
    ) -> tuple[str, Path | None]:
        canonical, path, _ = self.resolve_card_match(game_id, raw_name, runtime_paths)
        return canonical, path

    def resolve_any_game_detailed(
        self,
        raw_name: str,
        runtime_paths: RuntimePaths | None = None,
        *,
        enabled_games: Sequence[str] | None = None,
        allow_prefix: bool = True,
        allow_substring: bool = False,
        include_json: bool = False,
    ) -> tuple[list[tuple[str, str, Path]], dict[str, list[str]]]:
        """跨游戏搜索匹配卡片：优先返回精确(L1/L2)命中，无精确命中时返回前缀/包含(L3/L4)唯一命中与歧义表。"""
        paths = runtime_paths or get_runtime_paths()
        candidates = list(enabled_games) if enabled_games is not None else list(self._resolvers.keys())
        exact_hits: list[tuple[str, str, Path]] = []
        fuzzy_hits: list[tuple[str, str, Path]] = []
        exact_amb: dict[str, list[str]] = {}
        ambiguous_by_game: dict[str, list[str]] = {}

        for gid in candidates:
            gp = paths.for_game(gid)
            canonical, path, ambiguous, tier = self.get_resolver(gid)._resolve_in_dir(
                raw_name, gp.cards_dir, ".png",
                fallback_chars_dir=gp.chars_dir if include_json else None,
                allow_prefix=allow_prefix, allow_substring=allow_substring,
            )
            exact = tier in ("L1", "L2")
            if path is not None:
                (exact_hits if exact else fuzzy_hits).append((gid, canonical, path))
            elif ambiguous:
                (exact_amb if exact else ambiguous_by_game)[gid] = ambiguous

        if exact_hits or exact_amb:
            return exact_hits, exact_amb
        return fuzzy_hits, ambiguous_by_game

    def resolve_any_game(
        self,
        raw_name: str,
        runtime_paths: RuntimePaths | None = None,
        *,
        enabled_games: Sequence[str] | None = None,
        allow_prefix: bool = True,
        allow_substring: bool = False,
    ) -> list[tuple[str, str, Path]]:
        """在多个游戏作用域内搜索匹配卡片，返回 [(game_id, canonical_name, card_path)]。"""
        hits, ambiguous = self.resolve_any_game_detailed(
            raw_name,
            runtime_paths,
            enabled_games=enabled_games,
            allow_prefix=allow_prefix,
            allow_substring=allow_substring,
        )
        return [] if ambiguous else hits

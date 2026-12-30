"""角色图鉴的查询、分页和按文件版本更新的轻量本地索引。"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Sequence

from .aliases import normalize_key, safe_filename
from .card_transaction import card_guard
from .models import CatalogEntry, unique_catalog_entries
from .lineups import Lineup, lineups_from_guide
from .paths import GameRuntimePaths, RuntimePaths, resolved_runtime_path
from .quality import is_name_index
from .renderer import _file_revision
from .sync_result import SyncSnapshot

PAGE_SIZE = 12
UNKNOWN = "整理中"
_MISSING = "未收录"
_PREVIEW = "预告"
_UNVERIFIED = "待核实"
_REGISTRATION = {"已登记", "未登记"}
_WORDS = {
    "五星": "5星", "四星": "4星", "六星": "6星", "三星": "3星",
    "完整": "就绪", "攻略就绪": "就绪", "待补": "待补齐", "缺卡": _MISSING,
}
Revision = tuple[int, int, int] | None


def _tag(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(r"[\w·：+ /-]{1,20}", value.strip()):
        return value.strip()
    return ""


def _key(word: str) -> str:
    word = _WORDS.get(word, word)
    if word.upper() in {"A", "S", "B"}:
        word = word.upper() + "级"
    return normalize_key(word.replace("★", "星"))


@dataclass(frozen=True)
class AtlasQuery:
    game_id: str
    filters: tuple[str, ...] = ()
    page: int = 1
    text: bool = False
    online: bool = False

    @property
    def registration(self) -> str:
        return next((word for word in self.filters if word in _REGISTRATION), "")

    @classmethod
    def parse(cls, game_id: str, tokens: Sequence[str]) -> AtlasQuery:
        filters: list[str] = []
        page = None
        text = online = False
        for token in tokens:
            if token.lower() in {"文字", "文本", "text"}:
                text = True
            elif token.lower() in {"在线", "online"}:
                online = True
            elif token == "全部":
                continue
            elif match := re.fullmatch(r"(?:第)?([0-9]+)(?:页)?", token):
                number = match[1]
                if page is not None or len(number) > 4 or int(number) < 1:
                    raise ValueError("页码只能指定一次，请输入正整数，例如 第2页。")
                page = int(number)
            elif (len(filters) >= 5 or not re.fullmatch(r"[\w·★+]{1,20}", token)
                  or not _key(token) or token.endswith("页")):
                raise ValueError("请用空格分开筛选条件和页码，例如 /card 图鉴 鸣潮 热熔 5星 第1页。")
            elif token not in filters:
                filters.append(token)
        if _REGISTRATION.issubset(filters):
            raise ValueError("已登记和未登记只能选一个。")
        return cls(game_id, tuple(filters), page or 1, text, online)

    def command(self, game: str, page: int | None = None) -> str:
        items = ["/card 图鉴", game, *self.filters]
        if self.online:
            items.append("在线")
        if self.text:
            items.append("文字")
        items.append(f"第{page or self.page}页")
        return " ".join(items)


@dataclass(frozen=True)
class Entry:
    name: str
    status: str
    element: str = ""
    rank: str = ""
    traits: tuple[str, ...] = ()
    avatar: Path | None = None
    remote: str = field(default="", repr=False)
    revision: Revision = None
    teams: tuple[Lineup, ...] = field(default=(), repr=False)

    @property
    def online_only(self) -> bool:
        return self.status == _MISSING or self.preview

    @property
    def preview(self) -> bool:
        return self.status in {_PREVIEW, _UNVERIFIED}

    @property
    def details(self) -> str:
        return " · ".join(filter(None, (self.element, *self.traits)))

    def matches(self, filters: tuple[str, ...]) -> bool:
        tags = {_key(v) for v in (self.element, self.rank, self.status, *self.traits) if v}
        if self.preview:
            tags.add(_key(_PREVIEW))
        return all(_key(word) in tags for word in filters)


def _traits(profile: dict, build_role: Any = "") -> tuple[str, ...]:
    keys = ("weapon_type", "path", "specialty", "op_class", "role", "arc_compat")
    values = [_tag(profile.get(key)) for key in keys]
    values.append(_tag(build_role))
    return tuple(dict.fromkeys(v for v in values if v))


def _rank(profile: dict) -> str:
    grade = _tag(profile.get("rarity_grade")).upper()
    if grade in {"S", "A", "B"}:
        return grade + "级"
    stars = str(profile.get("rarity") or "")
    return stars + "星" if stars in {"1", "2", "3", "4", "5", "6"} else ""


def catalog_rows(entries: Sequence[CatalogEntry]) -> tuple[Entry, ...]:
    """只从当前目录保留可展示字段，不将 CatalogEntry 的占位星级当成真实稀有度。"""
    rows = []
    for item in unique_catalog_entries(entries):
        name = item.name.strip()
        if not name or safe_filename(name) != name or len(name) > 64:
            continue
        raw = item.raw if isinstance(item.raw, dict) else {}
        props = raw
        content = raw.get("content")
        if isinstance(content, dict) and content.get("star") and item.rarity:
            props = {**raw, "rarity": item.rarity}
        status = _PREVIEW if item.is_preview else _MISSING
        rows.append(Entry(name, status, _tag(item.element), _rank(props), _traits(props),
                          remote=item.icon_url if isinstance(item.icon_url, str) else ""))
    return tuple(rows)


def _avatar(gp: GameRuntimePaths, name: str, ch: dict, meta: dict) -> Path | None:
    raw = ch.get("avatar_local")
    if not isinstance(raw, str) or not raw:
        return None
    owner = safe_filename(name)
    if gp.game_id == "wuthering_waves":
        owner = str(meta.get("entry_id") or "")
        if not owner.isascii() or not owner.isdecimal():
            return None
    folder = gp.char_assets_dir / owner
    path = gp.data_dir / raw.replace("\\", "/")
    if (path.parent != folder or path.stem != "avatar"
            or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}):
        return None
    return path


def _from_local(adapter, gp, name, rev, data) -> Entry | None:
    if not data:
        return None
    ch = data["character"]
    if ch.get("name") != name:
        return None
    if is_name_index(data):
        return Entry(name, "姓名索引", revision=rev)
    status = "待补齐"
    if adapter.needs_recommendation_review(data):
        status = "待复核"
    elif adapter.check_guide_readiness(data).ready:
        status = "就绪"
    teams = lineups_from_guide(gp.game_id, name, data) if status == "就绪" else ()
    meta = data.get("meta") or {}
    role = meta.get("build_role") if meta.get("guide_sources") or meta.get("overrides_applied") else ""
    return Entry(name, status, _tag(ch.get("element")), _rank(ch), _traits(ch, role),
                 _avatar(gp, name, ch, meta), revision=rev, teams=teams)


def _inventory(gp: GameRuntimePaths) -> tuple[dict[str, Revision], set[str]]:
    """目录扫描只取文件名和版本，始终在恢复未完成事务之后进行。"""
    profiles, pictures = {}, set()
    with card_guard(gp):
        for folder, ext in ((gp.chars_dir, ".json"), (gp.cards_dir, ".png")):
            if resolved_runtime_path(folder) != folder:
                raise ValueError("图鉴目录不能使用符号链接。")
            for path in folder.glob("*" + ext):
                name = path.stem
                if (not name or name.startswith(".") or safe_filename(name) != name
                        or len(name) > 64 or path.is_symlink() or not path.is_file()):
                    continue
                rev = _file_revision(path)
                if rev and rev[1]:
                    if ext == ".json":
                        profiles[name] = rev
                    else:
                        pictures.add(name)
        # 损坏、空白或链接档案不能绕过身份检查降级为纯图片。
        for name in pictures - profiles.keys():
            path = gp.chars_dir / (name + ".json")
            if path.exists() or path.is_symlink():
                pictures.discard(name)
    return profiles, pictures


@dataclass(frozen=True)
class AtlasPage:
    query: AtlasQuery
    game: str
    entries: tuple[Entry, ...]
    total: int
    pages: int
    pending: int = 0
    facets: tuple[str, ...] = ()
    warning: str = ""

    @property
    def label(self) -> str:
        return " · ".join(word.upper() + "级" if word.upper() in {"A", "B", "S"} else word
                          for word in self.query.filters) or "全部角色"

    @property
    def note(self) -> str:
        notices = [self.warning] if self.warning else []
        if self.pending:
            notices.append(f"还有 {self.pending} 份资料正在整理，稍后可重新查询。")
        return "\n".join(notices)

    def text(self, interactive=True) -> str:
        source = "在线" if self.query.online and not self.warning else "本地"
        lines = [f"{self.game} · {source}图鉴｜{self.label}｜{self.total} 人｜{self.query.page}/{self.pages}"]
        if self.note:
            lines.append(self.note)
        if not self.entries:
            if self.total:
                lines.append(f"页码超出范围，请使用 {self.query.command(self.game, self.pages)}")
            elif self.query.filters:
                lines.append("当前没有符合全部条件的角色。")
                if self.query.registration == "已登记":
                    lines.append(f"查看全部登记请用 /card 我的角色 {self.game}")
                if self.facets:
                    lines.append("可用条件：" + "、".join(self.facets))
            else:
                lines.append("暂无可展示的角色。请先查完整卡，或使用在线图鉴。")
            return "\n".join(lines)
        for i, row in enumerate(self.entries, 1):
            details = " · ".join(filter(None, (row.rank, row.details, row.status)))
            lines.append(f"{i:02}  {row.name}｜{details}")
        if interactive:
            lines.append("2 分钟内发 /card 选 1 查卡" + (
                "，或 /card 登记 1 加入我的角色" if self.query.registration != "已登记" else ""
            ))
            actions = []
            if self.query.page > 1:
                actions.append("/card 上一页")
            if self.query.page < self.pages:
                actions.append("/card 下一页")
            if actions:
                lines.append("　".join(actions))
        else:
            lines.append(f"按全名查询：/card {self.game} <角色名>")
            if self.query.page < self.pages:
                lines.append(self.query.command(self.game, self.query.page + 1))
        return "\n".join(lines)


class AtlasIndex:
    """每个游戏只记轻量摘要。首查最多处理一页，其余旧档案分小批在后台整理。"""

    def __init__(self, adapter, paths: RuntimePaths):
        self.adapter = adapter
        self.paths = paths
        self.gp = paths.for_game(adapter.game_id)
        self._items: dict[str, tuple[Revision, Entry | None]] = {}
        self._pending: dict[str, Revision] = {}
        self._lock = threading.Lock()

    def _step(self, profiles, limit, start=0):
        self._items = {n: v for n, v in self._items.items() if profiles.get(n) == v[0]}
        names = sorted(profiles)
        self._pending = {n: profiles[n] for n in names[start:] + names[:start] if n not in self._items}
        return self._advance(limit)

    def _advance(self, limit):
        for name in list(self._pending)[:limit]:
            revision = self._pending.pop(name)
            try:
                snap, data = SyncSnapshot.read(self.gp, name)
                if snap.json_revision != revision:
                    continue
                row = _from_local(self.adapter, self.gp, name, revision, data)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError):
                row = None
            self._items[name] = revision, row
        return len(self._pending)

    def advance(self) -> int:
        with self._lock:
            return self._advance(4)

    def page(self, query: AtlasQuery, catalog: tuple[Entry, ...] = (), warning: str = "",
             owned: Sequence[str] | None = None) -> AtlasPage:
        registration = query.registration
        if registration and owned is None:
            raise ValueError("请先确认当前用户的登记状态。")
        registered = {normalize_key(n) for n in owned or ()}
        filters = tuple(word for word in query.filters if word not in _REGISTRATION)
        start = (query.page - 1) * PAGE_SIZE
        with self._lock:
            profiles, pictures = _inventory(self.gp)
            pending = self._step(profiles, PAGE_SIZE, 0 if query.filters else start)
            local = dict(self._items)
        remote = {r.name: r for r in catalog} if query.online else {}
        holds = self.adapter.catalog_holds(self.paths) if remote else None
        rows, facets = [], set()
        for name in sorted(profiles.keys() | pictures | remote.keys()):
            if registration and (normalize_key(name) in registered) != (registration == "已登记"):
                continue
            other = remote.get(name)
            if other and other.preview and holds is not None and normalize_key(name) not in holds:
                # 巡检可能比图鉴的姓名缓存更新。
                other = replace(other, status=_MISSING)
            if not self.adapter.allows_card_delivery(name, self.paths):
                # 预告只显示公开目录字段，不混用旧图、配队或本地档案数据。
                if not other or not (hold := self.adapter.catalog_hold(name, self.paths)):
                    continue
                row = replace(other, status=_UNVERIFIED if hold.unverified else _PREVIEW, revision=profiles.get(name))
            elif name in local:
                row = local[name][1]
                if row is None:
                    continue
            elif name in profiles:
                row = Entry(name, UNKNOWN, revision=profiles[name])
            elif name in pictures:
                row = Entry(name, "仅图片")
            else:
                row = other
            if row is None:
                continue
            if other and row is not other and not row.preview:
                row = replace(row, element=row.element or other.element, rank=row.rank or other.rank,
                              traits=row.traits or other.traits, remote=other.remote,
                              status=_PREVIEW if other.preview else row.status)
            facets.update(filter(None, (row.element, row.rank, row.status, *row.traits)))
            if row.matches(filters):
                rows.append(row)
        return AtlasPage(query, self.adapter.display_name, tuple(rows[start:start + PAGE_SIZE]),
                         len(rows), max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE),
                         pending, tuple(sorted(facets)[:24]), warning)

    def lineups(self, owner: str = "") -> tuple[list[Lineup], int]:
        """按指定的攻略或已有索引读取候选，剔除更新中的资料和暂缓开放的队员。"""
        pending = 0
        if owner:
            snap, data = SyncSnapshot.read(self.gp, owner)
            try:
                source = _from_local(self.adapter, self.gp, owner, snap.json_revision, data)
            except (TypeError, AttributeError, KeyError, ValueError, IndexError):
                source = None
            sources = [source] if source else []
        else:
            with self._lock:
                profiles, _ = _inventory(self.gp)
                pending = self._step(profiles, PAGE_SIZE)
                sources = [row for _, row in self._items.values() if row and row.teams]
        with card_guard(self.gp):
            teams = []
            for row in sorted(sources, key=lambda e: e.name):
                path = self.gp.chars_dir / (row.name + ".json")
                if not path.is_symlink() and row.revision == _file_revision(path):
                    teams.extend(row.teams)
        allowed = {n for n in {m for t in teams for m in t.members}
                   if self.adapter.allows_card_delivery(n, self.paths)}
        return [t for t in teams if allowed.issuperset(t.members)], pending

    def current(self, page: AtlasPage) -> bool:
        """输出前复核本页，避免等待头像或渲染期间资料被替换或改期。"""
        with card_guard(self.gp):
            for row in page.entries:
                path = self.gp.chars_dir / (row.name + ".json")
                if path.is_symlink() or _file_revision(path) != row.revision:
                    return False
                if row.status == "仅图片":
                    png = self.gp.cards_dir / (row.name + ".png")
                    if png.is_symlink() or not png.is_file():
                        return False
        for row in page.entries:
            if row.preview and self.adapter.tracks_previews:
                hold = self.adapter.catalog_hold(row.name, self.paths)
                if not hold or hold.unverified != (row.status == _UNVERIFIED):
                    return False
            elif not self.adapter.allows_card_delivery(row.name, self.paths):
                return False
        return True


def selected_path(gp: GameRuntimePaths, name: str) -> Path | None:
    """只认之前展示的全名。即使角色被删除也绝不再次做前缀/包含匹配。"""
    if not name or safe_filename(name) != name:
        return None
    with card_guard(gp):
        for folder, ext in ((gp.cards_dir, ".png"), (gp.chars_dir, ".json")):
            path = folder / (name + ext)
            if path.is_file() and resolved_runtime_path(path) == path and path.stat().st_size:
                return path
    return None

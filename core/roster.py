"""手动角色库。用户与会话联合隔离，文件中不保存账户标识或对话内容。"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path

from .aliases import AliasResolver, MultiGameAliasResolver, normalize_key, safe_filename
from .choices import Menu, Scope
from .paths import RuntimePaths, checked_game_id, resolved_runtime_path
from .storage import durable_write_text, file_lock, sync_directory

Roster = dict[str, list[str]]


class RosterError(Exception):
    """可直接展示给登记者的输入或状态错误。"""


def _valid_name(name: str) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 64 and name.isprintable()
            and safe_filename(name) == name and bool(normalize_key(name)))


def _decode(raw: str) -> Roster:
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("format") != 1 or not isinstance(data.get("games"), dict):
        raise ValueError("角色库结构不完整")
    for gid, names in data["games"].items():
        checked_game_id(gid)
        if not isinstance(names, list) or not all(_valid_name(n) for n in names):
            raise ValueError("角色名单不完整")
    return data["games"]


class RosterStore:
    def __init__(self, paths: RuntimePaths):
        self.folder = paths.data_dir / "rosters"

    def _path(self, scope: Scope) -> Path:
        if not all(scope):
            raise RosterError("无法确认当前会话和发送者，未读取或修改角色库。")
        key = hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode("utf-8")).hexdigest()
        path = self.folder / (key + ".json")
        if resolved_runtime_path(path) != path or path.is_symlink():
            raise RosterError("角色库路径异常，请联系管理员检查。")
        return path

    def _read(self, path: Path) -> Roster:
        try:
            return _decode(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (ValueError, RecursionError) as exc:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            path.replace(path.with_name(f"{path.name}.corrupt-{stamp}"))
            raise RosterError("角色库损坏，原文件已备份。本次操作未执行，请联系管理员恢复。") from exc

    def read(self, scope: Scope) -> Roster:
        path = self._path(scope)
        if not path.exists():
            return {}
        with file_lock(self.folder / ".lock"):
            return self._read(path)

    def update(self, scope: Scope, action: str, changes: Mapping[str, Sequence[str]]) -> tuple[Roster, int]:
        if action not in {"添加", "删除", "清空角色"}:
            raise RosterError("不支持的角色库操作。")
        path = self._path(scope)
        for gid, names in changes.items():
            checked_game_id(gid)
            if not all(_valid_name(name) for name in names):
                raise RosterError("角色名无效，本次未修改。")
        with file_lock(self.folder / ".lock"):
            current = self._read(path)
            if action == "清空角色" and not changes:
                changes = {game: [] for game in current}
            changed = 0
            for gid, names in changes.items():
                previous = {normalize_key(n): n for n in current.get(gid, [])}
                after = dict(previous)
                if action == "清空角色":
                    after.clear()
                for name in names:
                    key = normalize_key(name)
                    if action == "添加":
                        after.setdefault(key, name)
                    elif action == "删除":
                        after.pop(key, None)
                changed += len(previous.keys() ^ after.keys())
                if after:
                    current[gid] = sorted(after.values())
                else:
                    current.pop(gid, None)
            if changed:
                if current:
                    durable_write_text(path, json.dumps({"format": 1, "games": current}, ensure_ascii=False))
                else:
                    path.unlink(missing_ok=True)
                    sync_directory(path.parent)
            return current, changed


def resolve_batch(raw: str, candidates: Mapping[str, Sequence[str]], resolver: MultiGameAliasResolver,
                  labels: Mapping[str, str], *, hint: str = "") -> Roster:
    """只认全名和配置的别名。整批先消歧，任何名称不确定均不落盘。"""
    if len(raw) > 1024:
        raise RosterError("输入过长，请分批登记。")
    tokens = [s for s in re.split(r"[\s,，、]+", raw.strip()) if s]
    if not 1 <= len(tokens) <= 32:
        raise RosterError("请一次输入 1 至 32 位角色，用空格或逗号分隔。")
    index: dict[str, dict[str, set[str]]] = {}
    for gid, names in candidates.items():
        bucket = index.setdefault(gid, {})
        for name in names:
            if _valid_name(name):
                bucket.setdefault(normalize_key(name), set()).add(name)
    result: Roster = {}
    for token in tokens:
        matches = []
        for gid, bucket in index.items():
            canonical = resolver.resolve_name(gid, token)
            exact = bucket.get(normalize_key(token), set()) | bucket.get(normalize_key(canonical), set())
            matches.extend((gid, name) for name in sorted(exact))
        if not matches:
            raise RosterError(f"未识别「{token[:40]}」，本次未修改。请核对全名、游戏和当前会话的登记。{hint}")
        if len(matches) > 1:
            options = "、".join(f"{labels.get(g, g)} {n}" for g, n in matches[:6])
            raise RosterError(f"「{token}」有多个匹配：{options}。请指定游戏和全名，本次未修改。")
        game, name = matches[0]
        if name not in result.setdefault(game, []):
            result[game].append(name)
    return result


def known_characters(paths: RuntimePaths, gid: str, resolver: AliasResolver, catalog: Sequence[str]) -> list[str]:
    """本地名单、已经核验的目录和别名目标足以登记，无需另发网络请求。"""
    gp = paths.for_game(gid)
    names = set(AliasResolver.list_available_chars(gp.chars_dir))
    names.update(AliasResolver.list_available_cards(gp.cards_dir))
    names.update(resolver.exact.values())
    names.update(catalog)
    return sorted(n for n in names if _valid_name(n))


def roster_text(data: Roster, labels: Mapping[str, str], gid: str | None = None) -> str:
    lines = []
    for game, names in sorted(data.items()):
        if names and (gid is None or gid == game):
            lines.append(f"{labels.get(game, game)}（{len(names)}）\n" + "、".join(names))
    if not lines:
        return "当前会话暂无对应登记。请使用 /card 添加 <游戏> <角色名>，或从图鉴按编号登记。"
    return "我的角色 · 仅当前会话\n" + "\n".join(lines) + "\n发送 /card 我的配队 <游戏> 查看可用组合。"


def resolve_changes(store: RosterStore, scope: Scope, action: str, tokens: str, game_ids: Sequence[str],
                    resolver: MultiGameAliasResolver, paths: RuntimePaths, labels: Mapping[str, str],
                    catalogs: Mapping[str, Sequence[str]], *, online_games: Sequence[str] = ()) -> Roster:
    """在工作线程内处理本地文件。添加与删除都不触发目录探测或同步。"""
    if action == "清空角色":
        return {gid: [] for gid in game_ids}
    if action == "删除":
        saved = store.read(scope)
        options = {gid: saved[gid] for gid in game_ids if gid in saved}
        if not options:
            raise RosterError("当前会话没有可删除的登记角色。")
        return resolve_batch(tokens, options, resolver, labels, hint="\n发送 /card 我的角色 查看当前名单。")
    options = {gid: known_characters(paths, gid, resolver.get_resolver(gid), catalogs.get(gid, ()))
               for gid in game_ids}
    hint = ""
    if set(game_ids).intersection(online_games):
        game = labels[game_ids[0]] if len(game_ids) == 1 else "<游戏>"
        hint = f"\n可先发送 /card 图鉴 {game} 在线 文字，再用 /card 登记 1 按本页编号登记。"
    return resolve_batch(tokens, options, resolver, labels, hint=hint)


def save_changes(store: RosterStore, scope: Scope, action: str, changes: Roster,
                 labels: Mapping[str, str]) -> str:
    data, changed = store.update(scope, action, changes)
    remaining = sum(len(names) for names in data.values())
    if action == "清空角色":
        return f"已清除 {changed} 条登记，当前会话还登记了 {remaining} 位角色。"
    summary = "；".join(f"{labels.get(g, g)} · {'、'.join(names)}" for g, names in changes.items())
    if not changed:
        return f"名单未变。\n{summary}"
    msg = f"本次{action} {changed} 位，当前会话共登记 {remaining} 位。\n{summary}"
    if action == "添加":
        first = next(iter(changes))
        msg += f"\n发送 /card 我的配队 {labels[first]} 查看组合。"
    return msg


def from_menu(menu: Menu | None, args: str) -> Roster:
    if not menu or not menu.atlas or not menu.choices:
        raise RosterError("请先打开图鉴，在 2 分钟内按当前页的编号登记。")
    tokens = [s for s in re.split(r"[\s,，、]+", args) if s]
    if not tokens or len(tokens) > len(menu.choices):
        raise RosterError("请输入本页编号，例如 /card 登记 1 3")
    result = []
    for token in tokens:
        if not re.fullmatch(r"[0-9]{1,2}", token) or not 1 <= int(token) <= len(menu.choices):
            raise RosterError("有编号不在当前页，本次未修改。")
        item = menu.choices[int(token) - 1]
        if item.preview or item.game_id != menu.atlas.game_id:
            raise RosterError("不能登记预告或其他游戏的角色，本次未修改。")
        if item.name not in result:
            result.append(item.name)
    return {menu.atlas.game_id: result}

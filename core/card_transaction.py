"""单游戏卡片提交日志。持有同一把进程锁后才能恢复、发布或读取一组文件。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Iterator

from .paths import GameRuntimePaths, resolved_runtime_path
from .storage import durable_write_text, file_lock, staging_file, sync_directory


class CardRecoveryError(RuntimeError):
    """无法证明这一组文件一致，保留现场，不再读写或发送。"""


def game_for_directory(directory: Path) -> GameRuntimePaths | None:
    def in_game(path: Path) -> bool:
        return (os.path.normcase(path.name) in {"cards", "chars", "kb_docs"}
                and os.path.normcase(path.parent.parent.name) == "games")

    directory = Path(directory).absolute()
    resolved = resolved_runtime_path(directory)
    if not in_game(directory) and not in_game(resolved):
        return None
    if directory != resolved:
        raise ValueError("拒绝通过链接或相对跳转访问运行目录")
    return GameRuntimePaths.from_root(directory.parents[2], directory.parent.name)


def _local(path: Path) -> Path:
    if path.is_symlink() or resolved_runtime_path(path) != path:
        raise CardRecoveryError(f"拒绝通过链接访问卡片事务文件 {path.name}")
    return path


def _targets(gp: GameRuntimePaths, stem: str) -> dict[str, Path]:
    from .aliases import safe_filename

    if not isinstance(stem, str) or not stem or safe_filename(stem) != stem:
        raise ValueError("无效的卡片文件名")
    return {
        "png": _local(gp.cards_dir / f"{stem}.png"),
        "md": _local(gp.kb_docs_dir / f"{stem}.md"),
        "json": _local(gp.chars_dir / f"{stem}.json"),
    }


def _digest(path: Path, *, flush: bool = False) -> str | None:
    try:
        with path.open("r+b" if flush else "rb") as stream:
            if flush:
                os.fsync(stream.fileno())
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
            return digest.hexdigest()
    except FileNotFoundError:
        return None


def _copy(src: Path, dst: Path) -> str:
    # 恢复也使用副本，不消耗备份。回滚再次被打断后可从同一份日志继续。
    digest = hashlib.sha256()
    with src.open("rb") as source, staging_file(dst) as tmp:
        stat = os.fstat(source.fileno())
        with tmp.open("wb") as out:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                out.write(block)
                digest.update(block)
            out.flush()
            os.fsync(out.fileno())
        os.utime(tmp, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    sync_directory(dst.parent)
    return digest.hexdigest()


def _journal(gp: GameRuntimePaths) -> Path:
    return gp.cards_dir / ".card-transaction" / "state.json"


def _temporary(gp: GameRuntimePaths, name: str) -> Path:
    if not isinstance(name, str) or not re.fullmatch(r"\.[a-f0-9]{32}\.tmp\.png", name):
        raise ValueError("无效的临时卡片文件名")
    return _local(gp.cards_dir / name)


def _save(path: Path, state: dict) -> None:
    raw = json.dumps(state, ensure_ascii=False, sort_keys=True)
    checksum = hashlib.sha256(raw.encode()).hexdigest()
    durable_write_text(path, json.dumps({"state": state, "sha256": checksum}, ensure_ascii=False))


def _load(gp: GameRuntimePaths, path: Path) -> tuple[dict, dict[str, Path]]:
    raw = path.read_bytes()
    try:
        record = json.loads(raw)
        state = record["state"]
        canonical = json.dumps(state, ensure_ascii=False, sort_keys=True).encode()
        if (record["sha256"] != hashlib.sha256(canonical).hexdigest()
                or state["version"] != 1 or state["game_id"] != gp.game_id
                or state["status"] not in ("prepared", "committed")):
            raise ValueError("日志版本、归属或校验值有误")
        before, after = state["before"], state["after"]
        if (not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != after.keys()
                or set(after) not in ({"png"}, {"png", "json"}, {"png", "md", "json"})):
            raise ValueError("文件集合有误")
        hashes = [*after.values(), *(v for v in before.values() if v is not None)]
        if any(not isinstance(v, str) or not re.fullmatch("[0-9a-f]{64}", v) for v in hashes):
            raise ValueError("文件摘要有误")
        _temporary(gp, state["temporary"])
        return state, _targets(gp, state["stem"])
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        # 未知事务不能像普通空缓存那样重置，否则可能把半成品当成有效卡。
        if not any(path.parent.glob("state.json.corrupt-*")):
            _copy(path, path.with_name(f"{path.name}.corrupt-{time.time_ns()}"))
        raise CardRecoveryError(f"{gp.game_id} 卡片事务日志损坏，已保留现场") from exc


def _cleanup(path: Path) -> None:
    # 一致性已验证。先移除日志，避免清理中断后仍有日志引用已删除的备份。
    path.unlink()
    sync_directory(path.parent)
    _discard_backups(path)


def _discard_backups(path: Path) -> None:
    for key in ("png", "md", "json"):
        with suppress(OSError):
            (path.parent / f"{key}.before").unlink(missing_ok=True)


def _recover_locked(gp: GameRuntimePaths) -> None:
    path = _local(_journal(gp))
    try:
        path.lstat()
    except FileNotFoundError:
        return
    state, targets = _load(gp, path)
    before, after = state["before"], state["after"]
    current = {key: _digest(targets[key]) for key in after}
    if state["status"] == "prepared":
        restore = {}
        # 先整组核对。遇到人工修改或备份损坏时，禁止覆盖任何一个文件。
        for key, old in before.items():
            if current[key] == old:
                continue
            if current[key] not in (None, after[key]):
                raise CardRecoveryError(f"事务期间 {targets[key].name} 被其他程序修改，保留现场")
            backup = _local(path.parent / f"{key}.before")
            if old is not None and _digest(backup) != old:
                raise CardRecoveryError(f"{targets[key].name} 备份缺失或损坏，保留现场")
            restore[key] = backup
        for key, backup in restore.items():
            target = targets[key]
            if before[key] is None:
                target.unlink(missing_ok=True)
                sync_directory(target.parent)
            else:
                _copy(backup, target)
        if any(_digest(targets[key]) != old for key, old in before.items()):
            raise CardRecoveryError("旧卡恢复校验失败，保留日志重试")
    elif current != after:
        raise CardRecoveryError("已提交的卡片与日志不符，保留现场")
    tmp = _temporary(gp, state["temporary"])
    if _digest(tmp) == after["png"]:
        tmp.unlink(missing_ok=True)
    _cleanup(path)


@contextmanager
def card_guard(gp: GameRuntimePaths) -> Iterator[None]:
    """只保护本地快照，不跨网络、渲染、消息发送或 await 持锁。"""
    with ExitStack() as stack:
        try:
            stack.enter_context(file_lock(gp.cards_dir / ".commit.lock"))
            _recover_locked(gp)
        except (OSError, ValueError) as exc:
            raise CardRecoveryError(f"{gp.game_id} 卡片暂时无法恢复，保留现场重试") from exc
        yield


def recover_game(gp: GameRuntimePaths) -> None:
    """启动或进入同步前仅检查固定的日志路径，不遍历角色资料。"""
    try:
        _journal(gp).lstat()
    except FileNotFoundError:
        return
    with card_guard(gp):
        pass


@contextmanager
def guard_directory(directory: Path) -> Iterator[None]:
    """别名解析及独立导出也支持运行目录以外的普通文件。"""
    gp = game_for_directory(directory)
    if gp is None:
        yield
    elif not gp.cards_dir.is_dir() and not gp.chars_dir.is_dir():
        # 空实例不因一次未命中查询创建游戏目录。若正遇首次写入，丢弃未经锁保护的读结果。
        yield
        if (gp.cards_dir / ".commit.lock").exists():
            raise CardRecoveryError("首次写入与查卡重叠，请重试")
    else:
        with card_guard(gp):
            yield


@contextmanager
def pending_card(gp: GameRuntimePaths, png: Path, tmp: Path, texts: dict[Path, str]) -> Iterator[None]:
    """调用方已持有 card_guard。正式文件首次变更前，备份和准备日志必须都已落盘。"""
    targets = _targets(gp, png.stem)
    if png != targets["png"] or _temporary(gp, tmp.name) != tmp:
        raise ValueError("卡片路径不属于当前游戏")
    if set(texts) not in (set(), {targets["json"]}, {targets["md"], targets["json"]}):
        raise ValueError("卡片文件须同属一个游戏和角色")
    after = {"png": _digest(tmp, flush=True)}
    if not after["png"]:
        raise FileNotFoundError(tmp)
    after.update({key: hashlib.sha256(texts[p].encode()).hexdigest()
                  for key, p in targets.items() if p in texts})
    path = _local(_journal(gp))
    path.parent.mkdir(exist_ok=True)
    sync_directory(gp.cards_dir)
    if path.exists():
        raise CardRecoveryError("已有卡片提交待恢复，保留原日志")
    try:
        before = {}
        for key in after:
            src = targets[key]
            backup = _local(path.parent / f"{key}.before")
            try:
                src.stat()
            except FileNotFoundError:
                before[key] = None
            else:
                before[key] = _copy(src, backup)
                if _digest(backup) != before[key]:
                    raise CardRecoveryError(f"{src.name} 备份校验失败，已取消写入")
        state = {"version": 1, "game_id": gp.game_id, "stem": png.stem, "temporary": tmp.name,
                 "status": "prepared", "before": before, "after": after}
        _save(path, state)
    except BaseException:
        # 准备日志落盘前不会改动正式文件。写盘失败时及时释放未使用的备份空间。
        if not path.exists():
            _discard_backups(path)
        raise
    try:
        yield
        for key, expected in after.items():
            if _digest(targets[key]) != expected:
                raise CardRecoveryError(f"新卡 {targets[key].name} 写入校验失败")
            sync_directory(targets[key].parent)
        state["status"] = "committed"
        _save(path, state)
    except BaseException:
        _recover_locked(gp)
        raise
    _cleanup(path)

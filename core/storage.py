"""供各类缓存共用的同目录原子替换。"""

from __future__ import annotations

import errno
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkstemp
from typing import Iterator
from weakref import WeakValueDictionary

from .paths import resolved_runtime_path


_process_locks = WeakValueDictionary()
_locks_guard = threading.Lock()
_held = threading.local()


class DurabilityError(OSError):
    """文件已原子替换或删除，随后同步目录失败。已执行的增量不能重做。"""


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """同一路径的短临界区跨进程互斥，同一线程可重入。不得跨网络请求或 await 持有。"""
    path = Path(path).absolute()
    active = getattr(_held, "paths", None)
    if active is None:
        active = _held.paths = set()
    if path in active:
        yield
        return
    with _locks_guard:
        mutex = _process_locks.setdefault(path, threading.Lock())
    with mutex:
        if path.is_symlink() or resolved_runtime_path(path) != path:
            raise ValueError("锁文件路径包含链接")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                deadline = time.monotonic() + 30
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except PermissionError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            active.add(path)
            try:
                yield
            finally:
                active.remove(path)
                # 关闭句柄释放系统锁，进程异常结束时也一样。


def sync_directory(directory: Path) -> None:
    """支持目录 fsync 的平台同步目录项，Windows 上只对普通文件刷盘。"""
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(fd)


@contextmanager
def staging_file(target: Path) -> Iterator[Path]:
    """成功时才替换目标，失败时只清理本次调用独占的临时文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = mkstemp(dir=target.parent, prefix=f".{target.stem}.", suffix=f".tmp{target.suffix}")
    os.close(fd)
    tmp = Path(name)
    try:
        yield tmp
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    with staging_file(Path(path)) as tmp:
        tmp.write_text(content, encoding=encoding)


def durable_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    """先刷盘再替换，固定换行字节，便于事务核验写入的内容。"""
    path = Path(path)
    with staging_file(path) as tmp:
        with tmp.open("wb") as stream:
            stream.write(content.encode(encoding))
            stream.flush()
            os.fsync(stream.fileno())
    try:
        sync_directory(path.parent)
    except OSError as exc:
        raise DurabilityError(*exc.args) from exc

"""最后一项归零时短时保留随机修订，区分不同实例先后删除同一份库存。"""
from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path
from uuid import uuid4

from .choices import ATLAS_TTL
from .paths import resolved_runtime_path


class EmptyRevisions:
    """在库存写锁内使用。标记只含 16 个随机字节，撤销所需的数量只在原进程内存中。"""

    def __init__(self, folder: Path):
        self.folder = folder / ".undo"
        self._next_sweep = 0.0

    def _marker(self, path: Path) -> Path:
        marker = self.folder / path.stem
        if marker.is_symlink() or resolved_runtime_path(marker) != marker:
            raise OSError("库存撤销标记路径异常")
        return marker

    def exists(self, path: Path) -> bool:
        marker = self._marker(path)
        try:
            if not stat.S_ISREG(marker.lstat().st_mode):
                raise OSError("库存撤销标记不是普通文件")
        except FileNotFoundError:
            return False
        return True

    def issue(self, path: Path) -> bytes:
        marker = self._marker(path)
        self.folder.mkdir(exist_ok=True)
        revision = uuid4().bytes
        with marker.open("xb") as stream:
            stream.write(revision)
        return revision

    def matches(self, path: Path, revision: bytes) -> bool:
        if not self.exists(path):
            return False
        with self._marker(path).open("rb") as stream:
            return stream.read(len(revision) + 1) == revision

    def discard(self, path: Path) -> None:
        self._marker(path).unlink(missing_ok=True)

    def sweep(self, now: float) -> None:
        """各作用域直接寻址。只在启动后的首次操作和定期间隔回收遗留的过期标记。"""
        if now < self._next_sweep:
            return
        self._next_sweep = now + ATLAS_TTL
        cutoff = time.time() - ATLAS_TTL
        try:
            if self.folder.is_symlink() or resolved_runtime_path(self.folder) != self.folder:
                return
            with os.scandir(self.folder) as files:
                for entry in files:
                    if not re.fullmatch(r"[0-9a-f]{64}", entry.name):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
                            Path(entry.path).unlink()
                    except OSError:
                        continue
        except OSError:
            # 未建目录或无法回收时无需中断其他用户的操作。内存中的撤销时限独立生效。
            return

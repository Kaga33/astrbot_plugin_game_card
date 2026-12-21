"""供各类缓存共用的同目录原子替换。"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkstemp
from typing import Iterator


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
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    with staging_file(Path(path)) as tmp:
        tmp.write_text(content, encoding=encoding)

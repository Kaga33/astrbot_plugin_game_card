"""图鉴只渲染当前页。头像先校验来源和大小，再作为内联缩略图交给离线页面。"""
from __future__ import annotations

import asyncio
import base64
import io
import re
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .atlas import AtlasPage, Entry
from .help_card import load_game_icon_data_uri
from .paths import resolved_runtime_path
from .renderer import create_jinja_env

_CDN = {
    "prod-alicdn-community.kurobbs.com": "https://wiki.kurobbs.com/",
    "patchwiki.biligame.com": "https://wiki.biligame.com/",
    "cdn.prydwen.gg": "https://www.prydwen.gg/",
    "act-upload.mihoyo.com": "https://baike.mihoyo.com/",
    "uploadstatic.mihoyo.com": "https://baike.mihoyo.com/",
    "upload-bbs.miyoushe.com": "https://baike.mihoyo.com/",
    "upload-bbs.mihoyo.com": "https://baike.mihoyo.com/",
    "upload-static.mihoyo.com": "https://baike.mihoyo.com/",
}
_WIKI_AVATARS = {
    "act-upload.mihoyo.com": {
        "nap-obc-indep": "zzz", "wiki-user-upload": "genshin", "ys-obc": "genshin", "sr-wiki": "hsr",
    },
    "uploadstatic.mihoyo.com": {"ys-obc": "genshin"},
}
_MAX_BYTES = 3 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _thumbnail(raw: bytes) -> str:
    from PIL import Image

    if not raw or len(raw) > _MAX_BYTES:
        return ""
    with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as img:
        if img.width * img.height > 4_000_000 or min(img.size) < 16:
            return ""
        img.thumbnail((300, 300))
        out = io.BytesIO()
        img.convert("RGBA").save(out, format="PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode("ascii")


@lru_cache(maxsize=192)
def _online_avatar(url: str, proxy: str, period: int, game_id: str = "") -> str:
    """只允许项目已知的 HTTPS 素材站，禁止重定向。period 用于淘汰旧缓存。"""
    parts = urlsplit(url)
    referer = _CDN.get(parts.netloc.lower())
    if not referer or parts.scheme != "https" or not parts.path.startswith("/") or len(url) > 2048:
        return ""
    if prefixes := _WIKI_AVATARS.get(parts.hostname):
        prefix, _, asset = parts.path[1:].partition("/")
        owner = prefixes.get(prefix)
        if not owner or (game_id and owner != game_id) or parts.query or parts.fragment:
            return ""
        if not re.fullmatch(r"(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(?:png|webp|jpg|jpeg)", asset):
            return ""
    elif game_id in {"genshin", "hsr"}:
        return ""
    handlers = [_NoRedirect()]
    if proxy:
        handlers.append(ProxyHandler({"https": proxy}))
    req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": referer})
    with build_opener(*handlers).open(req, timeout=4) as resp:
        return _thumbnail(resp.read(_MAX_BYTES + 1))


def _local_avatar(path: Path) -> str:
    if path.is_file() and resolved_runtime_path(path) == path and path.stat().st_size <= _MAX_BYTES:
        with path.open("rb") as stream:
            return _thumbnail(stream.read(_MAX_BYTES + 1))
    return ""


def _avatar(row: Entry, online: bool, proxy: str, game_id: str = "") -> str:
    if row.avatar:
        try:
            local = _local_avatar(row.avatar)
            if local:
                return local
        except Exception:
            pass
    if online and row.remote:
        try:
            return _online_avatar(row.remote, proxy, int(time.monotonic() // 600), game_id)
        except Exception:
            pass
    return ""


async def atlas_html(page: AtlasPage, slots: asyncio.Semaphore, proxy: str = "", *, interactive=True) -> str:
    # 不能按某个用户的登记结果向外部素材站逐个发请求。
    online_icons = page.query.online and not page.query.registration

    async def resolve(row):
        async with slots:
            return await asyncio.to_thread(_avatar, row, online_icons, proxy, page.query.game_id)

    jobs = [asyncio.create_task(resolve(row)) for row in page.entries]
    try:
        if jobs:
            await asyncio.wait(jobs, timeout=7)
        icons = [job.result() if job.done() else "" for job in jobs]
    finally:
        for job in jobs:
            if not job.done():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
    icon = load_game_icon_data_uri(page.query.game_id, page.game)
    return create_jinja_env().get_template("atlas.html").render(
        page=page, icon=icon, tiles=list(zip(page.entries, icons)), interactive=interactive,
    )

"""多游戏角色一图流 - 轻量级 HTTP API 服务（零额外三方 Web 框架依赖，零 AstrBot 依赖）。

运行示例：
  python api_server.py --host 127.0.0.1 --port 8765

接口说明：
  GET /health                         健康检查与分游戏本地统计
  GET /games                          返回已注册游戏列表、别名与缓存计数
  GET /characters?game=zzz            列出指定游戏本地已有角色与卡片（默认 wuthering_waves）
  GET /card?game=zzz&name=星见雅      返回对应角色一图流 PNG 图片（默认 game=wuthering_waves）
"""

from __future__ import annotations

import argparse
import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from core import (
    DEFAULT_GAME_ID,
    PLUGIN_NAME,
    AliasResolver,
    RuntimePaths,
    discover_adapters,
    get_adapter,
    get_project_version,
    get_runtime_paths,
)

_RENDER_LOCK = threading.Lock()


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def dispatch_api_request(
    raw_path: str,
    *,
    runtime_paths: RuntimePaths | None = None,
    allow_online_sync: bool = False,
    proxy: str | None = None,
) -> tuple[HTTPStatus, str, bytes, dict[str, str]]:
    """纯函数路由分发：返回 (status, content_type, body_bytes, extra_headers)。"""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    qs = parse_qs(parsed.query)
    paths = runtime_paths or get_runtime_paths()
    adapters = discover_adapters()

    if path == "/games":
        games_payload = []
        for adapter in adapters:
            gp = paths.for_game(adapter.game_id)
            games_payload.append(
                {
                    "game_id": adapter.game_id,
                    "display_name": adapter.display_name,
                    "aliases": list(adapter.aliases),
                    "chars_count": len(AliasResolver.list_available_chars(gp.chars_dir)),
                    "cards_count": len(AliasResolver.list_available_cards(gp.cards_dir)),
                }
            )
        return HTTPStatus.OK, "application/json; charset=utf-8", _json_bytes({"games": games_payload}), {}

    if path == "/health":
        by_game: dict[str, dict[str, int]] = {}
        for adapter in adapters:
            gp = paths.for_game(adapter.game_id)
            by_game[adapter.game_id] = {
                "chars_count": len(AliasResolver.list_available_chars(gp.chars_dir)),
                "cards_count": len(AliasResolver.list_available_cards(gp.cards_dir)),
            }
        ww_stats = by_game.get(DEFAULT_GAME_ID, {"cards_count": 0, "chars_count": 0})
        return (
            HTTPStatus.OK,
            "application/json; charset=utf-8",
            _json_bytes(
                {
                    "status": "ok",
                    "service": PLUGIN_NAME,
                    "version": get_project_version(),
                    "cards_count": ww_stats["cards_count"],
                    "chars_count": ww_stats["chars_count"],
                    "online_sync_enabled": allow_online_sync,
                    "games": by_game,
                }
            ),
            {},
        )

    if path == "/characters":
        raw_game = (qs.get("game") or [DEFAULT_GAME_ID])[0].strip() or DEFAULT_GAME_ID
        try:
            adapter = get_adapter(raw_game)
        except KeyError as e:
            return HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", _json_bytes({"error": str(e)}), {}

        gp = paths.for_game(adapter.game_id)
        resolver = adapter.get_resolver(runtime_paths=paths)
        return (
            HTTPStatus.OK,
            "application/json; charset=utf-8",
            _json_bytes(
                {
                    "game_id": adapter.game_id,
                    "display_name": adapter.display_name,
                    "characters": resolver.list_available_chars(gp.chars_dir),
                    "cards": resolver.list_available_cards(gp.cards_dir),
                    "aliases_count": len(resolver.exact),
                }
            ),
            {},
        )

    if path == "/card":
        raw_game = (qs.get("game") or [DEFAULT_GAME_ID])[0].strip() or DEFAULT_GAME_ID
        raw_name = (qs.get("name") or [""])[0].strip()
        if not raw_name:
            return (
                HTTPStatus.BAD_REQUEST,
                "application/json; charset=utf-8",
                _json_bytes({"error": "缺少查询参数 name，例如 /card?game=zzz&name=星见雅"}),
                {},
            )

        try:
            adapter = get_adapter(raw_game)
        except KeyError as e:
            return HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", _json_bytes({"error": str(e)}), {}

        force_render = (qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
        force_sync = (qs.get("sync") or ["0"])[0].lower() in ("1", "true", "yes")

        try:
            with _RENDER_LOCK:
                kwargs: dict[str, Any] = {
                    "force_render": force_render,
                    "force_sync": force_sync,
                    "allow_online_sync": allow_online_sync,
                    "data_dir": paths.data_dir,
                }
                if proxy and adapter.game_id != DEFAULT_GAME_ID:
                    kwargs["proxy"] = proxy
                canonical, card_path = adapter.ensure_character_card(raw_name, **kwargs)
            png_bytes = card_path.read_bytes()
        except FileNotFoundError as e:
            return HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", _json_bytes({"error": str(e)}), {}
        except PermissionError as e:
            return HTTPStatus.FORBIDDEN, "application/json; charset=utf-8", _json_bytes({"error": str(e)}), {}
        except ValueError as e:
            return HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", _json_bytes({"error": str(e)}), {}
        except Exception as e:
            return (
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "application/json; charset=utf-8",
                _json_bytes({"error": f"生成或读取卡片失败: {e}"}),
                {},
            )

        extra_headers = {
            "Cache-Control": "public, max-age=300",
            "X-Game-Id": adapter.game_id,
            "X-Character-Name": quote(canonical),
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(card_path.name)}",
        }
        return HTTPStatus.OK, "image/png", png_bytes, extra_headers

    return (
        HTTPStatus.NOT_FOUND,
        "application/json; charset=utf-8",
        _json_bytes(
            {
                "error": f"未知路径: {path}",
                "endpoints": [
                    "/health",
                    "/games",
                    "/characters?game=zzz",
                    "/card?game=zzz&name=星见雅",
                ],
            }
        ),
        {},
    )


class CardHttpHandler(BaseHTTPRequestHandler):
    """处理 /card、/characters、/games、/health 请求的轻量 HTTP 处理器。"""

    allow_online_sync: bool = False
    runtime_paths: RuntimePaths | None = None
    proxy: str | None = None

    def log_message(self, format: str, *args) -> None:
        print(f"[HTTP] {self.address_string()} - {format % args}")

    def do_GET(self) -> None:
        status, content_type, body, extra_headers = dispatch_api_request(
            self.path,
            runtime_paths=self.runtime_paths,
            allow_online_sync=self.allow_online_sync,
            proxy=self.proxy,
        )
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in extra_headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="astrbot_plugin_game_card 多游戏角色一图流轻量 HTTP 接口服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument(
        "--allow-online-sync",
        action="store_true",
        help="本地缺失角色数据时是否允许在请求时自动联网抓取并渲染",
    )
    parser.add_argument(
        "--proxy",
        default=None,
        help="可选 HTTP/HTTPS 代理地址（如 http://127.0.0.1:7890）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="覆盖持久化数据目录路径（默认自动解析至 data/plugin_data/astrbot_plugin_game_card）",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    CardHttpHandler.allow_online_sync = bool(args.allow_online_sync)
    CardHttpHandler.runtime_paths = get_runtime_paths(args.data_dir)
    CardHttpHandler.proxy = args.proxy
    server = ThreadingHTTPServer((args.host, args.port), CardHttpHandler)
    print(f"[API] {PLUGIN_NAME} ({get_project_version()}) 多游戏一图流 HTTP 服务已启动: http://{args.host}:{args.port}")
    print(f"[API] 示例请求: http://{args.host}:{args.port}/card?game=zzz&name=星见雅")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[API] 收到中断信号，正在关闭服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

"""鸣潮角色一图流 - 轻量级 HTTP API 服务（零额外三方 Web 框架依赖）。

运行示例：
  python api_server.py --host 127.0.0.1 --port 8765

接口说明：
  GET /health               健康检查与本地数据统计
  GET /characters           列出本地已有角色与卡片列表
  GET /card?name=今汐       返回对应角色一图流 PNG 图片（可选 &refresh=1 强制离线重渲染）
"""

from __future__ import annotations

import argparse
import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

from core import AliasResolver, RuntimePaths, ensure_character_card, get_runtime_paths

_RENDER_LOCK = threading.Lock()


class CardHttpHandler(BaseHTTPRequestHandler):
    """处理 /card、/characters、/health 请求的轻量 HTTP 处理器。"""

    allow_online_sync: bool = False
    runtime_paths: RuntimePaths | None = None

    def log_message(self, format: str, *args) -> None:
        print(f"[HTTP] {self.address_string()} - {format % args}")

    def _send_json(self, status: HTTPStatus, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _send_png(self, png_bytes: bytes, canonical_name: str, filename: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(png_bytes)))
        self.send_header("Cache-Control", "public, max-age=300")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Character-Name", quote(canonical_name))
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        self.wfile.write(png_bytes)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query)
        paths = self.runtime_paths or get_runtime_paths()

        if path == "/health":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "cards_count": len(AliasResolver.list_available_cards(paths.cards_dir)),
                    "chars_count": len(AliasResolver.list_available_chars(paths.chars_dir)),
                    "online_sync_enabled": self.allow_online_sync,
                },
            )
            return

        if path == "/characters":
            resolver = AliasResolver()
            self._send_json(
                HTTPStatus.OK,
                {
                    "characters": resolver.list_available_chars(paths.chars_dir),
                    "cards": resolver.list_available_cards(paths.cards_dir),
                    "aliases_count": len(resolver.exact),
                },
            )
            return

        if path == "/card":
            raw_name = (qs.get("name") or [""])[0].strip()
            if not raw_name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "缺少查询参数 name，例如 /card?name=今汐"})
                return

            force_render = (qs.get("refresh") or ["0"])[0].lower() in ("1", "true", "yes")
            force_sync = (qs.get("sync") or ["0"])[0].lower() in ("1", "true", "yes")

            try:
                with _RENDER_LOCK:
                    canonical, card_path = ensure_character_card(
                        raw_name,
                        force_render=force_render,
                        force_sync=force_sync,
                        allow_online_sync=self.allow_online_sync,
                        data_dir=paths.data_dir,
                    )
                png_bytes = card_path.read_bytes()
            except FileNotFoundError as e:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(e)})
                return
            except PermissionError as e:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": str(e)})
                return
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"生成或读取卡片失败: {e}"})
                return

            self._send_png(png_bytes, canonical, card_path.name)
            return

        self._send_json(
            HTTPStatus.NOT_FOUND,
            {
                "error": f"未知路径: {path}",
                "endpoints": ["/health", "/characters", "/card?name=今汐"],
            },
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="鸣潮角色一图流轻量 HTTP 接口服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument(
        "--allow-online-sync",
        action="store_true",
        help="本地缺失角色数据时是否允许在请求时自动联网抓取并渲染",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="覆盖持久化数据目录路径（默认自动解析至 data/plugin_data/astrbot_plugin_ww_card）",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    CardHttpHandler.allow_online_sync = bool(args.allow_online_sync)
    CardHttpHandler.runtime_paths = get_runtime_paths(args.data_dir)
    server = ThreadingHTTPServer((args.host, args.port), CardHttpHandler)
    print(f"[API] 鸣潮一图流 HTTP 服务已启动: http://{args.host}:{args.port}")
    print(f"[API] 示例请求: http://{args.host}:{args.port}/card?name=今汐")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[API] 收到中断信号，正在关闭服务...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

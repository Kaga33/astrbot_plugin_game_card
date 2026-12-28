"""多游戏角色一图流 - 轻量级 HTTP API 服务（零额外三方 Web 框架依赖，零 AstrBot 依赖）。

运行示例：
  python api_server.py --host 127.0.0.1 --port 8765

接口说明：
  GET /health                         健康检查与分游戏本地统计
  GET /games                          返回已注册游戏列表、别名与缓存计数
  GET /characters?game=zzz            列出指定游戏本地已有角色与卡片（默认 wuthering_waves）
  GET /card?game=zzz&name=星见雅      返回对应角色一图流 PNG 图片（默认 game=wuthering_waves）
  GET /materials?game=ww&name=安娜&name=长离&target=突破+2-4+3-5  本地材料需求与分项 JSON
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import threading
import time
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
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
    normalize_key,
)
from core.card_transaction import CardRecoveryError, recover_game
from core.catalog import CatalogCache, SyncCooldown
from core.games.base import CardDeliveryHeld
from core.material_export import (
    MaterialChanged,
    MaterialUnavailable,
    local_plan,
    plan_payload,
)
from core.materials import (
    MAX_CHARACTERS,
    MaterialAmbiguity,
    MaterialError,
    MaterialNotFound,
    parse_query,
)

_CATALOG_CACHE = CatalogCache()
_SYNC_COOLDOWN_LOCK = threading.Lock()
_SyncKey = tuple[Path, str, str]
_LAST_ONLINE_SYNC_AT: dict[_SyncKey, float] = {}


def _reserve_online_sync(key: _SyncKey, cooldown: float, reserved: dict[_SyncKey, float] | None = None) -> int:
    """所有联网入口按同一角色计时。返回需等待的秒数，0 表示已取得本次名额。"""
    with _SYNC_COOLDOWN_LOCK:
        now = time.monotonic()
        for stale in [k for k, ts in _LAST_ONLINE_SYNC_AT.items() if now - ts >= cooldown]:
            _LAST_ONLINE_SYNC_AT.pop(stale, None)
        last_ts = _LAST_ONLINE_SYNC_AT.get(key)
        if last_ts is not None and (remaining := cooldown - (now - last_ts)) > 0:
            return math.ceil(remaining)
        _LAST_ONLINE_SYNC_AT[key] = now
        if reserved is not None:
            reserved[key] = now
        return 0


def _extract_request_token(
    qs: dict[str, list[str]],
    headers: Mapping[str, str] | None,
) -> str:
    if headers:
        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        auth = lowered.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        x_tok = lowered.get("x-api-token", "")
        if x_tok:
            return x_tok
    return str((qs.get("token") or [""])[0]).strip()


def _json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _recovery_unavailable() -> tuple[HTTPStatus, str, bytes, dict[str, str]]:
    return (HTTPStatus.SERVICE_UNAVAILABLE, "application/json; charset=utf-8",
            _json_bytes({"error": "卡片恢复未完成，已暂停读取，请检查运行目录。"}), {"Cache-Control": "no-store"})


def _materials(qs: dict[str, list[str]], paths: RuntimePaths) -> tuple[HTTPStatus, str, bytes, dict[str, str]]:
    """只计算公开档案的需求。无论服务是否允许同步，此路由都不联网或加载聊天用户记录。"""
    def response(status: HTTPStatus, payload: dict):
        return status, "application/json; charset=utf-8", _json_bytes(payload), {"Cache-Control": "no-store"}

    try:
        if set(qs) - {"game", "name", "target", "token"}:
            raise MaterialError("仅支持 game、name 和 target 参数。查材料不会触发同步。")
        if any(len(values) != 1 for key, values in qs.items() if key != "name"):
            raise MaterialError("只有 name 可以重复提供。")
        names = tuple(value.strip() for value in qs.get("name", ()))
        if not 1 <= len(names) <= MAX_CHARACTERS:
            raise MaterialError("请提供 1 至 4 个 name 参数，每个参数对应一名角色。")
        if any(not normalize_key(n) or len(n) > 128 or not n.isprintable() or "/" in n or "\\" in n for n in names):
            raise MaterialError("角色名无效，请逐个填写 name。")
        game = qs.get("game", [DEFAULT_GAME_ID])[0].strip()
        try:
            adapter = get_adapter(game)
        except KeyError as exc:
            raise MaterialError("游戏未注册，请查看 /games。") from exc
        raw = qs.get("target", [""])[0]
        query = parse_query(raw, (), game_id=adapter.game_id, fixed_names=names, allow_display=False)
        if "target" in qs and not (query.group or query.slot):
            raise MaterialError("target 不能为空。计算养成合计时请省略此参数。")
        plan = local_plan(query, adapter, paths)
        return response(HTTPStatus.OK, plan_payload(plan))
    except MaterialNotFound as exc:
        return response(HTTPStatus.NOT_FOUND, {"error": str(exc)})
    except (MaterialAmbiguity, MaterialChanged, CardDeliveryHeld) as exc:
        return response(HTTPStatus.CONFLICT, {"error": str(exc)})
    except MaterialUnavailable as exc:
        return response(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
    except MaterialError as exc:
        return response(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
    except CardRecoveryError:
        return _recovery_unavailable()
    except (OSError, ValueError, RecursionError):
        return response(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "本地材料档案暂时无法读取。"})


def dispatch_api_request(
    raw_path: str,
    *,
    runtime_paths: RuntimePaths | None = None,
    allow_online_sync: bool = False,
    proxy: str | None = None,
    api_token: str | None = None,
    headers: Mapping[str, str] | None = None,
    sync_cooldown_seconds: float = 0.0,
) -> tuple[HTTPStatus, str, bytes, dict[str, str]]:
    """纯函数路由分发：返回 (status, content_type, body_bytes, extra_headers)。"""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    qs = parse_qs(parsed.query, keep_blank_values=path == "/materials")
    paths = runtime_paths or get_runtime_paths()
    adapters = discover_adapters()

    expected_token = str(api_token or "").strip()
    if expected_token and path != "/health":
        supplied_token = _extract_request_token(qs, headers)
        if not supplied_token or not hmac.compare_digest(supplied_token.encode(), expected_token.encode()):
            return (
                HTTPStatus.UNAUTHORIZED,
                "application/json; charset=utf-8",
                _json_bytes({"error": "未授权：缺少或无效的 API Token"}),
                {"WWW-Authenticate": "Bearer"},
            )

    if path == "/materials":
        return _materials(qs, paths)

    try:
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
    except CardRecoveryError:
        return _recovery_unavailable()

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
        reserved: dict[_SyncKey, float] = {}

        def reserve(stem: str) -> int:
            # 只有需要联网的已消歧角色占用名额。前缀、英文标识和所有外号使用同一个键。
            key = (paths.data_dir, adapter.game_id, normalize_key(stem) or stem)
            return _reserve_online_sync(key, sync_cooldown_seconds, reserved)

        try:
            kwargs: dict[str, Any] = {
                "force_render": force_render,
                "force_sync": force_sync,
                "allow_online_sync": allow_online_sync,
                "data_dir": paths.data_dir,
            }
            if allow_online_sync:
                kwargs["catalog_cache"] = _CATALOG_CACHE
                if sync_cooldown_seconds > 0:
                    kwargs["sync_gate"] = reserve
            if proxy:
                kwargs["proxy"] = proxy
            canonical, card_path = adapter.ensure_character_card(raw_name, **kwargs)
            png_bytes = adapter.load_card_image(paths.for_game(adapter.game_id), card_path)
        except CardDeliveryHeld as exc:
            # 阶段二才确认的预告也不占冷却。旧请求不能撤回其他请求新取得的名额。
            with _SYNC_COOLDOWN_LOCK:
                for key, stamp in reserved.items():
                    if _LAST_ONLINE_SYNC_AT.get(key) == stamp:
                        _LAST_ONLINE_SYNC_AT.pop(key)
            return HTTPStatus.CONFLICT, "application/json; charset=utf-8", _json_bytes({"error": str(exc)}), {}
        except CardRecoveryError:
            return _recovery_unavailable()
        except SyncCooldown as exc:
            return (HTTPStatus.TOO_MANY_REQUESTS, "application/json; charset=utf-8",
                    _json_bytes({"error": str(exc)}), {"Retry-After": str(exc.seconds)})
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
            "Cache-Control": "private, no-store" if expected_token else "public, max-age=300",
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
                    "/materials?game=ww&name=安娜&name=长离&target=突破+2-4+3-5",
                ],
            }
        ),
        {},
    )


class CardHttpHandler(BaseHTTPRequestHandler):
    """处理 /card、/materials、/characters、/games、/health 请求的轻量 HTTP 处理器。"""

    allow_online_sync: bool = False
    runtime_paths: RuntimePaths | None = None
    proxy: str | None = None
    api_token: str = ""
    sync_cooldown_seconds: float = 0.0
    cors_origin: str = "*"

    def log_message(self, format: str, *args) -> None:
        # 不记录原始请求行，旧客户端可能通过查询参数传入凭据。
        path = getattr(self, "path", "").split("?", 1)[0]
        print(f"[HTTP] {self.address_string()} - {self.command} {path!r}")

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        if self.cors_origin:
            self.send_header("Access-Control-Allow-Origin", self.cors_origin)
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, X-Api-Token")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        status, content_type, body, extra_headers = dispatch_api_request(
            self.path,
            runtime_paths=self.runtime_paths,
            allow_online_sync=self.allow_online_sync,
            proxy=self.proxy,
            api_token=self.api_token or None,
            headers=dict(self.headers.items()),
            sync_cooldown_seconds=self.sync_cooldown_seconds,
        )
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if self.cors_origin:
            self.send_header("Access-Control-Allow-Origin", self.cors_origin)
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
        "--token",
        default=None,
        help="可选 API 访问鉴权 Token（默认读取环境变量 GAME_CARD_API_TOKEN；/health 免鉴权）",
    )
    parser.add_argument(
        "--sync-cooldown",
        type=float,
        default=30.0,
        help="开启 --allow-online-sync 时同角色在线同步冷却秒数（默认 30，0 表示不限制）",
    )
    parser.add_argument(
        "--cors-origin",
        default="*",
        help="Access-Control-Allow-Origin 响应头（默认 *）",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="覆盖持久化数据目录路径（默认自动解析至 data/plugin_data/astrbot_plugin_game_card）",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    effective_token = str(
        args.token if args.token is not None else os.environ.get("GAME_CARD_API_TOKEN", "")
    ).strip()
    CardHttpHandler.allow_online_sync = bool(args.allow_online_sync)
    CardHttpHandler.runtime_paths = get_runtime_paths(args.data_dir)
    for adapter in discover_adapters():
        try:
            recover_game(CardHttpHandler.runtime_paths.for_game(adapter.game_id))
        except (CardRecoveryError, OSError, ValueError) as exc:
            print(f"[WARN] {adapter.game_id} 卡片恢复未完成，保留现场: {exc}")
    CardHttpHandler.proxy = args.proxy
    CardHttpHandler.api_token = effective_token
    CardHttpHandler.sync_cooldown_seconds = max(0.0, float(args.sync_cooldown)) if args.allow_online_sync else 0.0
    CardHttpHandler.cors_origin = str(args.cors_origin or "").strip()

    if args.allow_online_sync and args.host not in ("127.0.0.1", "localhost", "::1") and not effective_token:
        print(
            "[WARN] 服务正在非本地地址上开放 --allow-online-sync 且未配置 --token，"
            "建议设置 --token 或环境变量 GAME_CARD_API_TOKEN 防止未授权触发 Playwright 爬取！"
        )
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

"""`X-Mino-Client: console|studio` 写接口门禁。完整 RBAC 之前先按产品切面拦。"""
from __future__ import annotations

import re

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# (path 前缀正则, 被禁的方法)
_CONSOLE_DENY: list[tuple[str, set[str]]] = [
    (r"^/settings/ai/providers(/|$)", {"PUT", "POST", "DELETE"}),
    (r"^/settings/ai/usage$", {"PUT", "POST"}),
    (r"^/case-runner(/|$)", {"POST", "PUT", "DELETE"}),
    (r"^/project(/|$)", {"POST", "PUT", "DELETE"}),
    (r"^/hitl(/|$)", {"POST", "PUT", "DELETE"}),
    (r"^/schedule(/|$)", {"POST", "PUT", "DELETE"}),
    (r"^/app-automation(/|$)", {"POST", "PUT", "PATCH", "DELETE"}),
    (r"^/nav-fsm(/|$)", {"POST", "PUT", "PATCH", "DELETE"}),
    (r"^/task(/|$)", {"POST", "PUT", "DELETE"}),
    (r"^/runtime/nodes/install-token$", {"POST"}),
    (r"^/runtime/nodes/[^/]+/command$", {"POST"}),
    (r"^/runtime/nodes/[^/]+/plugins(/|$)", {"POST"}),
]
_STUDIO_DENY: list[tuple[str, set[str]]] = [
    (r"^/settings/ai/jobs(/|$)", {"PUT", "POST"}),
    (r"^/settings/robots(/|$)", {"POST", "PUT", "DELETE"}),
    (r"^/me/studio-nav$", {"PUT"}),
]


def _hit(rules: list[tuple[str, set[str]]], path: str, method: str) -> bool:
    for pattern, methods in rules:
        if method in methods and re.search(pattern, path):
            return True
    return False


def _api_token_allowed(path: str, method: str) -> bool:
    """助手 token / MCP token 只能走工具表里登记过的路由。"""
    from mino_nexus.assistant.assistant_tools import route_allowed

    return route_allowed(method, path)


class ClientGateMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            denial = self._denial(Request(scope))
            if denial is not None:
                await denial(scope, receive, send)
                return
        await self.app(scope, receive, send)

    @staticmethod
    def _denial(request: Request) -> Response | None:
        if request.method == "OPTIONS":
            return None
        auth = str(request.headers.get("authorization") or "").strip()
        raw = auth[7:].strip() if auth.lower().startswith("bearer ") else auth
        if raw.startswith(("mino_probe_", "mino_oat_")) and request.url.path != "/mcp":
            return JSONResponse({"detail": "这个令牌只能访问 MCP"}, status_code=403)
        if raw.startswith("mino_ort_") and request.url.path != "/mcp":
            return JSONResponse({"detail": "刷新令牌不能当作访问令牌"}, status_code=403)
        if raw.startswith(("mino_mcp_", "mino_ast_")):
            if request.url.path == "/mcp" and raw.startswith("mino_mcp_"):
                return None
            if not _api_token_allowed(request.url.path, request.method.upper()):
                return JSONResponse(
                    {"detail": "助手 / MCP 只能调用工具表里登记过的接口"},
                    status_code=403,
                )
        client = str(request.headers.get("x-mino-client") or "").strip().lower()
        path = request.url.path
        method = request.method.upper()
        if client == "console" and _hit(_CONSOLE_DENY, path, method):
            return JSONResponse(
                {"detail": "控制台不能改模型密钥或下发用例。这些在 Mino Studio。"},
                status_code=403,
            )
        if client == "studio" and _hit(_STUDIO_DENY, path, method):
            return JSONResponse(
                {"detail": "该写操作仅允许 Mino Console（如 Jobs 编排、Studio 侧栏策略）。"},
                status_code=403,
            )
        return None

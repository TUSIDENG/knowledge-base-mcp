"""索引自动化管理 API 与 Web 状态页路由；页面由 Jinja2 模板渲染。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.templating import Jinja2Templates

from .. import tool
from ..common import resource_root
from ..config import load_registry
from .mcp_tools import automation, mcp


def web_root() -> Path:
    """返回 Web 模板与静态资源目录，源码运行与 PyInstaller 冻结版路径一致。"""
    return resource_root() / "kb_gateway" / "api" / "web"


templates = Jinja2Templates(directory=str(web_root() / "templates"))


def _api_error(exc: Exception) -> JSONResponse:
    """把管理 API 参数和定位错误转换为合适的 HTTP 响应。

    Args:
        exc: 路由处理中的已知异常。

    Returns:
        包含错误信息的 JSON 响应。
    """
    status = 404 if isinstance(exc, (KeyError, FileNotFoundError)) else 400
    if isinstance(exc, RuntimeError):
        status = 500
    return JSONResponse({"error": str(exc).strip("'\"")}, status_code=status)


async def _json_object(request: Request) -> dict[str, Any]:
    """读取并要求请求体为 JSON 对象，避免模糊参数类型。

    Args:
        request: Starlette 请求。

    Returns:
        JSON 对象字典；空请求体按空对象处理。
    """
    raw = await request.body()
    if not raw:
        return {}
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return payload


@mcp.custom_route("/api/kbs/{kb_id}/index-status", methods=["GET"])
async def api_index_status(request: Request) -> Response:
    """返回指定知识库的实时索引状态。"""
    try:
        kb_id = request.path_params["kb_id"]
        return JSONResponse(tool.kb_stat(load_registry(), kb_id))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/jobs", methods=["GET"])
async def api_jobs(request: Request) -> Response:
    """按可选 kb_id 和 status 过滤返回持久化任务。"""
    try:
        limit = int(request.query_params.get("limit", "100"))
        jobs = automation.jobs(
            kb_id=request.query_params.get("kb_id"),
            status=request.query_params.get("status"),
            limit=limit,
        )
        return JSONResponse({"jobs": jobs})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/jobs/{job_id}/retry", methods=["POST"])
async def api_job_retry(request: Request) -> Response:
    """将失败任务重新放入后台队列。"""
    try:
        return JSONResponse(automation.retry(request.path_params["job_id"]))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/kbs/{kb_id}/reindex", methods=["POST"])
async def api_reindex(request: Request) -> Response:
    """接收 hook、Web 或手工通知，校验后只异步入队。"""
    try:
        payload = await _json_object(request)
        full = payload.get("full", False)
        if not isinstance(full, bool):
            raise ValueError("full 必须是布尔值")
        job = automation.enqueue(
            request.path_params["kb_id"],
            ref=payload.get("ref"),
            full=full,
            observed_rev=payload.get("observed_rev"),
            source=str(payload.get("source") or "web"),
        )
        return JSONResponse(job, status_code=202)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError, json.JSONDecodeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/", methods=["GET"])
async def api_index_page(request: Request) -> Response:
    """展示所有注册知识库和最近任务，操作均复用异步管理 API。"""
    try:
        listing = tool.kb_list(load_registry())
        return templates.TemplateResponse(request, "index.html", {"kbs": listing["knowledge_bases"]})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/static/{path:path}", methods=["GET"])
async def api_static(request: Request) -> Response:
    """提供模板引用的 CSS/JS，解析后校验路径仍在 static 目录内，防止目录穿越。"""
    root = (web_root() / "static").resolve()
    target = (root / request.path_params["path"]).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return JSONResponse({"error": "静态资源不存在"}, status_code=404)
    return FileResponse(target)

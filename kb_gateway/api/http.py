"""管理 API 与 Web 管理面路由；页面与 HTMX 片段由 Jinja2 渲染。"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.templating import Jinja2Templates

from .. import tool
from ..common import resource_root
from ..config import load_registry
from ..services import proposals as proposal_service
from .mcp_tools import automation, mcp


def web_root() -> Path:
    """返回 Web 模板与静态资源目录，源码运行与 PyInstaller 冻结版路径一致。"""
    return resource_root() / "kb_gateway" / "api" / "web"


templates = Jinja2Templates(directory=str(web_root() / "templates"))


def kind_label(kind: str) -> str:
    """把模型用途标识转成页面展示名。"""
    return {"text": "文本", "vision": "视觉", "ocr": "OCR"}.get(kind, kind)


templates.env.globals["kind_label"] = kind_label

# Web 表单允许修改的注册表字段；hooks 与 gateway_url 仍只走 CLI/MCP。
_KB_FIELDS = (
    "repo",
    "knowledge_root",
    "source_type",
    "index_mode",
    "index_ref",
    "serve_refs",
    "display_name",
    "vector_enabled",
    "include",
    "exclude",
    "default_authority",
    "default_write",
    "allow_working_ref",
    "prefix_rules",
)

_FORM_DEFAULTS: dict[str, Any] = {
    "kb_id": "",
    "display_name": "",
    "repo": "",
    "knowledge_root": "knowledge",
    "source_type": "external",
    "index_mode": "",
    "index_ref": "main",
    "vector_enabled": True,
    "default_authority": "note",
    "default_write": "proposal_only",
    "allow_working_ref": False,
    "include": ["**/*.md"],
    "exclude": ["**/.obsidian/**", "**/.trash/**"],
}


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


async def _form_object(request: Request) -> dict[str, str]:
    """读取 urlencoded 表单并转为字符串字典。

    Args:
        request: HTMX 或普通表单提交请求。

    Returns:
        字段名到字符串值的映射。
    """
    form = await request.form()
    return {key: str(value) for key, value in form.items()}


def _kb_kwargs(payload: dict[str, Any]) -> dict[str, Any]:
    """从 JSON 请求中提取 kb_register 支持的字段。

    Args:
        payload: 请求体。

    Returns:
        仅包含显式提供字段的关键字参数；列表字段同时接受字符串。
    """
    kwargs: dict[str, Any] = {}
    for key in _KB_FIELDS:
        if key not in payload:
            continue
        value = payload[key]
        kwargs[key] = _payload_list(value) if key in {"include", "exclude", "serve_refs"} else value
    return kwargs


def _payload_list(value: Any) -> list[str]:
    """把 API 传入的列表或文本归一化为字符串列表。

    Args:
        value: 列表、逗号分隔或换行分隔文本。

    Returns:
        去除空白后的字符串列表。
    """
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [line.strip() for line in value.replace(",", "\n").splitlines() if line.strip()]
    return []


def _fragment_error(exc: Exception) -> HTMLResponse:
    """把片段请求异常渲染成可读 HTML，避免 HTMX 注入 JSON。

    Args:
        exc: 路由处理中的已知异常。

    Returns:
        错误提示片段。
    """
    message = html.escape(str(exc).strip("'\""))
    return HTMLResponse(f'<div class="error">操作失败：{message}</div>', status_code=400)


def _render(request: Request, name: str, context: dict[str, Any], **kwargs: Any) -> Response:
    """统一渲染模板并允许附加响应头。

    Args:
        request: Starlette 请求。
        name: 模板文件名。
        context: 模板变量。
        **kwargs: 传递给 TemplateResponse 的额外参数，例如 headers。

    Returns:
        渲染后的 HTML 响应。
    """
    return templates.TemplateResponse(request, name, context, **kwargs)


def _toast_headers(message: str, level: str = "success", **events: bool) -> dict[str, str]:
    """构造 HX-Trigger，让前端统一弹出提示，并可同时触发刷新事件。

    前端 app.js 监听 ``toast``、``refreshIndex`` 等自定义事件；提示默认 3 秒后消失，
    级别决定配色（success 绿、error 红、warning 黄、info 蓝）。

    Args:
        message: 提示文本。
        level: 提示级别，success / error / warning / info。
        **events: 额外需要触发的 HTMX 自定义事件名。

    Returns:
        可直接传给响应构造函数的 headers 字典。
    """
    payload: dict[str, Any] = {"toast": {"message": message, "level": level}}
    payload.update(events)
    # HTTP 头只接受 latin-1，中文必须转成 \uXXXX 转义，浏览器侧 JSON.parse 会还原。
    return {"HX-Trigger": json.dumps(payload)}


# ---------------------------------------------------------------------------
# 索引状态与任务
# ---------------------------------------------------------------------------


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
    """按可选 kb_id、status 与 scope 过滤返回持久化任务。"""
    try:
        limit = int(request.query_params.get("limit", "100"))
        jobs = automation.jobs(
            kb_id=request.query_params.get("kb_id"),
            status=request.query_params.get("status"),
            limit=limit,
            scope=request.query_params.get("scope"),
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
        force = payload.get("force", False)
        if not isinstance(force, bool):
            raise ValueError("force 必须是布尔值")
        job = automation.enqueue(
            request.path_params["kb_id"],
            ref=payload.get("ref"),
            full=full,
            observed_rev=payload.get("observed_rev"),
            source=str(payload.get("source") or "web"),
            force=force,
        )
        return JSONResponse(job, status_code=202)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError, json.JSONDecodeError) as exc:
        return _api_error(exc)


# ---------------------------------------------------------------------------
# 知识库配置 API
# ---------------------------------------------------------------------------


@mcp.custom_route("/api/kbs", methods=["GET"])
async def api_kbs(request: Request) -> Response:
    """列出知识库配置与实时索引状态。"""
    try:
        return JSONResponse(tool.kb_list(load_registry()))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/kbs", methods=["POST"])
async def api_kb_create(request: Request) -> Response:
    """新增知识库并记录审计；kb_id 已存在时拒绝。"""
    try:
        payload = await _json_object(request)
        kb_id = str(payload.get("kb_id") or "").strip()
        if not kb_id:
            raise ValueError("kb_id 不能为空")
        ctx = load_registry()
        if any(kb.kb_id == kb_id for kb in ctx.registry.knowledge_bases):
            raise ValueError(f"kb_id 已存在：{kb_id}")
        result = tool.kb_register(ctx, kb_id, **_kb_kwargs(payload))
        proposal_service.record_kb_audit(
            load_registry(), "web", "kb.created", kb_id, {"repo": result["knowledge_base"]["repo"]}
        )
        return JSONResponse(result, status_code=201)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError, json.JSONDecodeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/kbs/{kb_id}", methods=["GET"])
async def api_kb_get(request: Request) -> Response:
    """返回单个知识库的配置与索引状态。"""
    try:
        ctx = load_registry()
        kb_id = request.path_params["kb_id"]
        kb = ctx.kb(kb_id)
        return JSONResponse({"knowledge_base": kb.model_dump(mode="json"), "status": tool.kb_stat(ctx, kb_id)})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/kbs/{kb_id}", methods=["PATCH"])
async def api_kb_update(request: Request) -> Response:
    """部分更新已有知识库配置并记录审计。"""
    try:
        payload = await _json_object(request)
        kb_id = request.path_params["kb_id"]
        ctx = load_registry()
        ctx.kb(kb_id)
        result = tool.kb_register(ctx, kb_id, **_kb_kwargs(payload))
        proposal_service.record_kb_audit(
            load_registry(), "web", "kb.updated", kb_id, {"fields": sorted(_kb_kwargs(payload))}
        )
        return JSONResponse(result)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError, json.JSONDecodeError) as exc:
        return _api_error(exc)


# ---------------------------------------------------------------------------
# 提案 API
# ---------------------------------------------------------------------------


@mcp.custom_route("/api/proposals", methods=["GET"])
async def api_proposals(request: Request) -> Response:
    """按状态和知识库列出提案摘要。"""
    try:
        limit = int(request.query_params.get("limit", "100"))
        items = proposal_service.list_proposals(
            load_registry(),
            status=request.query_params.get("status"),
            kb_id=request.query_params.get("kb_id"),
            limit=limit,
        )
        return JSONResponse({"proposals": items})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/proposals/{proposal_id}", methods=["GET"])
async def api_proposal_get(request: Request) -> Response:
    """返回单条提案详情与审计记录。"""
    try:
        return JSONResponse(proposal_service.get_proposal(load_registry(), request.path_params["proposal_id"]))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/proposals/{proposal_id}/approve", methods=["POST"])
async def api_proposal_approve(request: Request) -> Response:
    """批准提案；stale 或非 pending 提案会被拒绝。"""
    try:
        payload = await _json_object(request)
        reviewer = str(payload.get("reviewer") or request.headers.get("X-Agent-Id") or "web")
        result = proposal_service.approve_proposal(
            load_registry(),
            request.path_params["proposal_id"],
            reviewer=reviewer,
            note=payload.get("note"),
        )
        return JSONResponse(result)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError, json.JSONDecodeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/proposals/{proposal_id}/reject", methods=["POST"])
async def api_proposal_reject(request: Request) -> Response:
    """拒绝 pending 或 stale 提案。"""
    try:
        payload = await _json_object(request)
        reviewer = str(payload.get("reviewer") or request.headers.get("X-Agent-Id") or "web")
        return JSONResponse(
            proposal_service.reject_proposal(
                load_registry(),
                request.path_params["proposal_id"],
                reviewer=reviewer,
                note=payload.get("note"),
            )
        )
    except (KeyError, ValueError, FileNotFoundError, RuntimeError, json.JSONDecodeError) as exc:
        return _api_error(exc)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


@mcp.custom_route("/", methods=["GET"])
async def page_status(request: Request) -> Response:
    """索引状态页，表格由 HTMX 片段轮询刷新。"""
    return _render(request, "index.html", {"active": "status"})


@mcp.custom_route("/kbs", methods=["GET"])
async def page_kbs(request: Request) -> Response:
    """知识库配置页。"""
    return _render(request, "kbs.html", {"active": "kbs"})


@mcp.custom_route("/proposals", methods=["GET"])
async def page_proposals(request: Request) -> Response:
    """提案列表页，支持按状态过滤。"""
    return _render(
        request,
        "proposals.html",
        {"active": "proposals", "status": request.query_params.get("status") or ""},
    )


@mcp.custom_route("/proposals/{proposal_id}", methods=["GET"])
async def page_proposal(request: Request) -> Response:
    """提案详情页，详情片段由 HTMX 加载。"""
    return _render(
        request,
        "proposal.html",
        {"active": "proposals", "proposal_id": request.path_params["proposal_id"]},
    )


# ---------------------------------------------------------------------------
# HTMX 片段
# ---------------------------------------------------------------------------


@mcp.custom_route("/partials/status", methods=["GET"])
async def partial_status(request: Request) -> Response:
    """返回索引状态表片段。"""
    try:
        return _render(request, "_status_table.html", {"kbs": tool.kb_list(load_registry())["knowledge_bases"]})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/partials/jobs", methods=["GET"])
async def partial_jobs(request: Request) -> Response:
    """返回最近任务表片段，支持按作用域筛选知识库与模型任务。"""
    try:
        scope = request.query_params.get("scope") or None
        return _render(request, "_jobs_table.html", {"jobs": automation.jobs(limit=100, scope=scope), "scope": scope})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/partials/kbs/reindex/{kb_id}", methods=["POST"])
async def partial_reindex(request: Request) -> Response:
    """HTMX 触发增量重建：异步入队后返回状态表，并用提示说明实际结果。"""
    try:
        job = automation.enqueue(request.path_params["kb_id"], source="web", force=True)
        status = str(job.get("status") or "")
        if not job.get("job_id"):
            message, level = "重建请求未生成任务，请查看服务日志", "error"
        elif job.get("deduplicated"):
            message, level = f"已有 {status} 状态的索引任务，已复用", "warning"
        else:
            message, level = f"已提交增量重建任务（{str(job['job_id'])[:8]}）", "success"
        return _render(
            request,
            "_status_table.html",
            {"kbs": tool.kb_list(load_registry())["knowledge_bases"]},
            headers=_toast_headers(message, level, refreshIndex=True),
        )
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/partials/jobs/retry/{job_id}", methods=["POST"])
async def partial_job_retry(request: Request) -> Response:
    """HTMX 重试失败任务后返回刷新后的任务表，并沿用作用域筛选。"""
    try:
        job = automation.retry(request.path_params["job_id"])
        deduplicated = bool(job.get("deduplicated"))
        message = "已有活动任务，已复用" if deduplicated else f"任务已重新入队（{str(job.get('job_id'))[:8]}）"
        scope = request.query_params.get("scope") or None
        return _render(
            request,
            "_jobs_table.html",
            {"jobs": automation.jobs(limit=100, scope=scope), "scope": scope},
            headers=_toast_headers(message, "warning" if deduplicated else "success", refreshIndex=True),
        )
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/partials/kbs", methods=["GET"])
async def partial_kbs(request: Request) -> Response:
    """返回知识库配置表片段。"""
    try:
        return _render(request, "_kb_table.html", {"kbs": tool.kb_list(load_registry())["knowledge_bases"]})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


def _form_values(kb: dict[str, Any] | None = None) -> dict[str, Any]:
    """合并表单默认值与已有知识库配置。

    Args:
        kb: 已有知识库字典；为空时返回新增默认值。

    Returns:
        模板可直接读取的字段字典。
    """
    values = dict(_FORM_DEFAULTS)
    if kb:
        values.update({key: kb.get(key) for key in _FORM_DEFAULTS if key in kb})
        values["index_mode"] = kb.get("index_mode") or ""
    return values


@mcp.custom_route("/partials/kb-form", methods=["GET"])
async def partial_kb_form(request: Request) -> Response:
    """返回新增知识库表单。"""
    return _render(request, "_kb_form.html", {"values": _form_values(), "mode": "create"})


@mcp.custom_route("/partials/kb-form/{kb_id}", methods=["GET"])
async def partial_kb_edit_form(request: Request) -> Response:
    """返回编辑知识库表单。"""
    try:
        kb = load_registry().kb(request.path_params["kb_id"]).model_dump(mode="json")
        return _render(request, "_kb_form.html", {"values": _form_values(kb), "mode": "edit"})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/partials/kbs", methods=["POST"])
async def partial_kb_save(request: Request) -> Response:
    """处理新增/编辑表单；成功后返回空表单并通知列表刷新。"""
    form = await _form_object(request)
    try:
        mode = form.get("mode") or "create"
        kb_id = str(form.get("kb_id") or "").strip()
        if not kb_id:
            raise ValueError("kb_id 不能为空")
        ctx = load_registry()
        exists = any(kb.kb_id == kb_id for kb in ctx.registry.knowledge_bases)
        if mode == "create" and exists:
            raise ValueError(f"kb_id 已存在：{kb_id}")
        if mode == "edit" and not exists:
            raise KeyError(f"未知 kb_id：{kb_id}")
        kwargs: dict[str, Any] = {
            "display_name": form.get("display_name") or None,
            "knowledge_root": form.get("knowledge_root") or None,
            "source_type": form.get("source_type") or None,
            "index_mode": form.get("index_mode") or None,
            "index_ref": form.get("index_ref") or None,
            "vector_enabled": form.get("vector_enabled") in {"on", "true", "1"},
            "allow_working_ref": form.get("allow_working_ref") in {"on", "true", "1"},
            "default_authority": form.get("default_authority") or None,
            "default_write": form.get("default_write") or None,
        }
        if form.get("repo"):
            kwargs["repo"] = form["repo"]
        if "include" in form:
            kwargs["include"] = _payload_list(form["include"])
        if "exclude" in form:
            kwargs["exclude"] = _payload_list(form["exclude"])
        result = tool.kb_register(ctx, kb_id, **kwargs)
        proposal_service.record_kb_audit(
            load_registry(),
            "web",
            "kb.created" if result["action"] == "created" else "kb.updated",
            kb_id,
            {"repo": result["knowledge_base"]["repo"]},
        )
        action = "创建" if result["action"] == "created" else "更新"
        return _render(
            request,
            "_kb_form.html",
            {"values": _form_values(), "mode": "create", "saved": True},
            headers=_toast_headers(f"知识库已{action}", "success", refresh=True, closeKbDialog=True),
        )
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        values = _form_values()
        values.update(form)
        values["vector_enabled"] = form.get("vector_enabled") in {"on", "true", "1"}
        values["allow_working_ref"] = form.get("allow_working_ref") in {"on", "true", "1"}
        return _render(
            request,
            "_kb_form.html",
            {"values": values, "mode": form.get("mode") or "create", "error": str(exc).strip("'\"")},
        )


@mcp.custom_route("/partials/proposals", methods=["GET"])
async def partial_proposals(request: Request) -> Response:
    """返回提案列表片段。"""
    try:
        items = proposal_service.list_proposals(load_registry(), status=request.query_params.get("status") or None)
        return _render(request, "_proposal_table.html", {"proposals": items})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/partials/proposal/{proposal_id}", methods=["GET"])
async def partial_proposal(request: Request) -> Response:
    """返回提案详情与审计记录片段。"""
    try:
        data = proposal_service.get_proposal(load_registry(), request.path_params["proposal_id"])
        data["can_review"] = data["proposal"]["status"] == "pending"
        return _render(request, "_proposal_detail.html", data)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/partials/proposal/{proposal_id}/approve", methods=["POST"])
async def partial_proposal_approve(request: Request) -> Response:
    """HTMX 批准提案并返回刷新后的详情。"""
    try:
        form = await _form_object(request)
        result = proposal_service.approve_proposal(
            load_registry(),
            request.path_params["proposal_id"],
            reviewer="web",
            note=form.get("note") or None,
        )
        data = proposal_service.get_proposal(load_registry(), request.path_params["proposal_id"])
        data["can_review"] = False
        message = "已批准并写入知识库"
        if result.get("pending_commit"):
            message += "；git-object 库需提交后才会被索引"
        if result.get("index_error"):
            message += f"，但索引入队失败：{result['index_error']}"
        elif result.get("index_job"):
            message += f"，索引任务 {result['index_job'].get('job_id') or '已就绪'}"
        data["message"] = message
        return _render(request, "_proposal_detail.html", data, headers=_toast_headers(message, "success"))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _render_proposal_error(request, exc)


@mcp.custom_route("/partials/proposal/{proposal_id}/reject", methods=["POST"])
async def partial_proposal_reject(request: Request) -> Response:
    """HTMX 拒绝提案并返回刷新后的详情。"""
    try:
        form = await _form_object(request)
        proposal_service.reject_proposal(
            load_registry(),
            request.path_params["proposal_id"],
            reviewer="web",
            note=form.get("note") or None,
        )
        data = proposal_service.get_proposal(load_registry(), request.path_params["proposal_id"])
        data["can_review"] = False
        data["message"] = "已拒绝该提案"
        return _render(
            request,
            "_proposal_detail.html",
            data,
            headers=_toast_headers("已拒绝该提案", "success"),
        )
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _render_proposal_error(request, exc)


def _render_proposal_error(request: Request, exc: Exception) -> Response:
    """审核失败时仍渲染详情，并在片段内显示错误信息。

    Args:
        request: Starlette 请求。
        exc: 审核异常。

    Returns:
        带错误提示的提案详情片段。
    """
    try:
        data = proposal_service.get_proposal(load_registry(), request.path_params["proposal_id"])
    except (KeyError, ValueError, FileNotFoundError, RuntimeError):
        return _fragment_error(exc)
    data["can_review"] = data["proposal"]["status"] == "pending"
    data["error"] = str(exc).strip("'\"")
    return _render(request, "_proposal_detail.html", data)


# ---------------------------------------------------------------------------
# 向量模型管理
# ---------------------------------------------------------------------------


def _model_manager():
    """构造模型管理器，默认使用当前注册表路径。"""
    from ..models.manager import ModelManager

    return ModelManager()


@mcp.custom_route("/models", methods=["GET"])
async def page_models(request: Request) -> Response:
    """模型配置页；下载设置随页面静态渲染，避免被轮询片段覆盖输入。"""
    try:
        download = _model_manager().download_settings()
    except (KeyError, ValueError, FileNotFoundError, RuntimeError):
        download = {}
    return _render(request, "models.html", {"active": "models", "download": download})


@mcp.custom_route("/partials/models", methods=["GET"])
async def partial_models(request: Request) -> Response:
    """返回模型表格片段，供 HTMX 轮询刷新。"""
    try:
        data = _model_manager().list_profiles()
        return _render(request, "_model_table.html", data)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _fragment_error(exc)


@mcp.custom_route("/api/models", methods=["GET"])
async def api_models_list(request: Request) -> Response:
    """列出全部 profile 及运行时状态。"""
    try:
        return JSONResponse(_model_manager().list_profiles())
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models", methods=["POST"])
async def api_models_create(request: Request) -> Response:
    """新增 profile。"""
    try:
        payload = await _json_object(request)
        profile = _model_manager().upsert_profile(payload)
        return JSONResponse(profile, status_code=201)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/runtime", methods=["GET"])
async def api_models_runtime(request: Request) -> Response:
    """返回 local-models 全局安装状态。"""
    try:
        return JSONResponse(_model_manager().install_status())
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/install", methods=["POST"])
async def api_models_install(request: Request) -> Response:
    """入队 local-models 安装并唤醒 worker。"""
    try:
        result = _model_manager().enqueue_install()
        automation.wake()
        return JSONResponse(result)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/inventory", methods=["GET"])
async def api_models_inventory(request: Request) -> Response:
    """返回已安装和推荐的本地文本/视觉模型，供配置弹窗选择。"""
    try:
        return JSONResponse(_model_manager().list_profiles()["local_models"])
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/settings", methods=["GET"])
async def api_models_settings_get(request: Request) -> Response:
    """返回全局下载设置。"""
    try:
        return JSONResponse(_model_manager().download_settings())
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/settings", methods=["POST"])
async def api_models_settings_save(request: Request) -> Response:
    """保存下载来源、镜像地址与 HuggingFace 代理。"""
    try:
        payload = await _json_object(request)
        return JSONResponse(_model_manager().save_download_settings(payload))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/open-folder", methods=["POST"])
async def api_models_open_folder(request: Request) -> Response:
    """用系统文件管理器打开已安装模型的缓存快照目录。"""
    try:
        payload = await _json_object(request)
        result = _model_manager().open_installed_model(
            str(payload.get("model") or ""), payload.get("revision") or None
        )
        return JSONResponse(result)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}", methods=["GET"])
async def api_model_get(request: Request) -> Response:
    """读取单个 profile。"""
    try:
        return JSONResponse(_model_manager().get_profile(request.path_params["profile_id"]))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}", methods=["PATCH"])
async def api_model_update(request: Request) -> Response:
    """更新 profile（按 profile_id 覆盖）。"""
    try:
        payload = await _json_object(request)
        manager = _model_manager()
        profile_id = request.path_params["profile_id"]
        current = manager.get_profile(profile_id)
        current.update(payload)
        current["profile_id"] = profile_id
        return JSONResponse(manager.upsert_profile(current))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}", methods=["DELETE"])
async def api_model_delete(request: Request) -> Response:
    """删除 profile（活动 profile 拒绝）。"""
    try:
        _model_manager().delete_profile(request.path_params["profile_id"])
        return JSONResponse({"deleted": True})
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}/test", methods=["POST"])
async def api_model_test(request: Request) -> Response:
    """探测线上 profile 连通性。"""
    try:
        return JSONResponse(_model_manager().test(request.path_params["profile_id"]))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}/activate", methods=["POST"])
async def api_model_activate(request: Request) -> Response:
    """切换文本或视觉活动 profile，代次变化自动入队全量重建。"""
    try:
        payload = await _json_object(request)
        result = _model_manager().activate(request.path_params["profile_id"], payload.get("kind", "text"))
        automation.wake()
        return JSONResponse(result)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}/download", methods=["POST"])
async def api_model_download(request: Request) -> Response:
    """入队本地模型预加载/下载。"""
    try:
        result = _model_manager().enqueue_download(request.path_params["profile_id"])
        automation.wake()
        return JSONResponse(result)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}/start", methods=["POST"])
async def api_model_start(request: Request) -> Response:
    """启动本地模型（预热）或标记线上模型 running。"""
    try:
        result = _model_manager().start(request.path_params["profile_id"])
        automation.wake()
        return JSONResponse(result)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


@mcp.custom_route("/api/models/{profile_id}/stop", methods=["POST"])
async def api_model_stop(request: Request) -> Response:
    """停止本地模型并清空 embedder 缓存。"""
    try:
        return JSONResponse(_model_manager().stop(request.path_params["profile_id"]))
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

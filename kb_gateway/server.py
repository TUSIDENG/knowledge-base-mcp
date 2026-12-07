"""MCP stdio/HTTP 服务、索引自动化管理 API 与简单状态页。"""

from __future__ import annotations

import json
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from . import tools
from .services.automation import AutomationService
from .config import load_registry

INSTRUCTIONS = (
    "本服务提供共享知识库的检索能力。step1 先调用 kb_list 确认 kb_id 与可检索分区；"
    "step2 用 kb_search 带 kb_id + prefixes 做窄范围检索；step3 用 kb_read 按 path 或 doc_id 取原文。"
    "结果中的 git_ref 是溯源依据，回答时请引用 path 与 heading。"
    "首次接入或新增知识目录时，调用 kb_register 写回注册表，再用 kb_reindex 触发索引。"
    "需要提交后自动触发索引时，同机可直接 kb_register(install_hooks=true) 安装 post-commit/post-merge；"
    "远程客户端改用 kb_hooks_template 获取脚本内容与目标路径，"
    "再由 Agent 以 LF 换行写入本地仓库的 .git/hooks。"
)

mcp = MCPServer("kb-gateway", version="0.1.0", instructions=INSTRUCTIONS)
automation = AutomationService()


def _run(handler) -> dict[str, Any]:
    """在每次 MCP 调用中加载独立注册表，并把可读错误返回客户端。"""
    try:
        return handler(load_registry())
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return {"error": str(exc).strip("'\"")}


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


@mcp.tool()
def kb_init_guide(
    source_type: str = "embedded",
    repo: str | None = None,
    knowledge_root: str = "knowledge",
    check: bool = False,
) -> dict[str, Any]:
    """返回创建知识库的完整指引与模板（不写文件）；check=true 时只读校验指定仓库。"""
    return _run(lambda ctx: tools.kb_init_guide(ctx, source_type, repo, knowledge_root, check))


@mcp.tool()
def kb_hooks_template(kb_id: str, url: str = "http://127.0.0.1:8787") -> dict[str, Any]:
    """返回 post-commit / post-merge 脚本内容与目标路径（不写文件），由 Agent 写入本地仓库。"""
    return _run(lambda ctx: tools.kb_hooks_template(ctx, kb_id, url))


@mcp.tool()
def kb_register(
    kb_id: str,
    repo: str | None = None,
    knowledge_root: str | None = None,
    source_type: str | None = None,
    index_mode: str | None = None,
    index_ref: str | None = None,
    serve_refs: list[str] | None = None,
    display_name: str | None = None,
    vector_enabled: bool | None = None,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    default_authority: str | None = None,
    default_write: str | None = None,
    allow_working_ref: bool | None = None,
    prefix_rules: list[dict] | None = None,
    install_hooks: bool = False,
    gateway_url: str = "http://127.0.0.1:8787",
) -> dict[str, Any]:
    """注册或更新知识库目录与索引设置，写回注册表；缺省参数保持原值。install_hooks=true 时同机安装 Git hooks。"""
    try:
        ctx = load_registry()
    except FileNotFoundError:
        from .cli import initialize_registry

        initialize_registry()
        ctx = load_registry()
    try:
        return tools.kb_register(
            ctx,
            kb_id,
            repo=repo,
            knowledge_root=knowledge_root,
            source_type=source_type,
            index_mode=index_mode,
            index_ref=index_ref,
            serve_refs=serve_refs,
            display_name=display_name,
            vector_enabled=vector_enabled,
            include=include,
            exclude=exclude,
            default_authority=default_authority,
            default_write=default_write,
            allow_working_ref=allow_working_ref,
            prefix_rules=prefix_rules,
            install_hooks=install_hooks,
            gateway_url=gateway_url,
        )
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return {"error": str(exc).strip("'\"")}


@mcp.tool()
def kb_list(include_prefixes: bool = False) -> dict[str, Any]:
    """列出已注册知识库、向量开关、索引状态、dirty 与队列数量。"""
    return _run(lambda ctx: tools.kb_list(ctx, include_prefixes))


@mcp.tool()
def kb_search(
    kb_id: str,
    query: str,
    prefixes: list[str] | None = None,
    filters: dict | None = None,
    top_k: int = 8,
    mode: str = "hybrid",
) -> dict[str, Any]:
    """在单个知识库内混合检索；prefixes 限定目录，filters 支持元数据过滤。"""
    return _run(lambda ctx: tools.kb_search(ctx, kb_id, query, prefixes, filters, top_k, mode))


@mcp.tool()
def kb_read(
    kb_id: str | None = None,
    path: str | None = None,
    doc_id: str | None = None,
    with_frontmatter: bool = True,
) -> dict[str, Any]:
    """按 path 或 doc_id 读取文档原文与 front matter。"""
    return _run(lambda ctx: tools.kb_read(ctx, kb_id, path, doc_id, with_frontmatter))


@mcp.tool()
def kb_stat(kb_id: str, prefixes: list[str] | None = None) -> dict[str, Any]:
    """返回单库文档统计、observed/indexed 版本、dirty、队列计数与最后错误。"""
    return _run(lambda ctx: tools.kb_stat(ctx, kb_id, prefixes))


@mcp.tool()
def kb_reindex(kb_id: str, ref: str | None = None, full: bool = False) -> dict[str, Any]:
    """异步创建持久化索引任务并立即返回 job_id，不在 MCP 请求中执行 embedding。"""
    if automation.running:
        try:
            return automation.enqueue(kb_id, ref=ref, full=full, source="mcp")
        except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
            return {"error": str(exc).strip("'\"")}
    return _run(lambda ctx: tools.kb_reindex(ctx, kb_id, ref, full))


_INDEX_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>知识库索引状态</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 2rem; color: #172033; background: #f7f8fa; }
    h1 { font-size: 1.5rem; } h2 { margin-top: 2rem; font-size: 1.15rem; }
    table { width: 100%; border-collapse: collapse; background: white; }
    th, td { padding: .65rem; border-bottom: 1px solid #e4e7ec; text-align: left; vertical-align: top; }
    th { background: #eef1f5; } td.rev { max-width: 15rem; overflow-wrap: anywhere; }
    button { cursor: pointer; padding: .35rem .6rem; } #error { color: #b42318; white-space: pre-wrap; }
  </style>
</head>
<body>
  <h1>知识库索引状态</h1>
  <p>后台异步索引，每 3 秒刷新。Git 未提交修改只显示 waiting_commit。</p>
  <div id="error"></div>
  <h2>知识库</h2>
  <table><thead><tr><th>KB</th><th>状态</th><th>observed_rev</th><th>indexed_rev</th>
    <th>dirty / 路径</th><th>活动任务</th><th>最后错误</th><th>操作</th></tr></thead><tbody id="kbs"></tbody></table>
  <h2>最近任务</h2>
  <table><thead><tr><th>job_id</th><th>KB / ref</th><th>状态</th><th>尝试</th><th>来源</th><th>错误</th><th>操作</th></tr></thead>
    <tbody id="jobs"></tbody></table>
  <script>
    const kbs = __KBS__;
    function cell(row, value, className = '') {
      const element = document.createElement('td');
      element.textContent = value ?? '';
      element.className = className;
      row.appendChild(element);
      return element;
    }
    async function request(url, options) {
      const response = await fetch(url, options);
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || response.statusText);
      return payload;
    }
    async function reindex(kbId) {
      await request(`/api/kbs/${encodeURIComponent(kbId)}/reindex`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({full: false})
      });
      await refresh();
    }
    async function retry(jobId) {
      await request(`/api/jobs/${encodeURIComponent(jobId)}/retry`, {method: 'POST'});
      await refresh();
    }
    async function refresh() {
      const error = document.getElementById('error');
      try {
        const statuses = await Promise.all(kbs.map(kb => request(`/api/kbs/${kb.kb_id}/index-status`)));
        const body = document.getElementById('kbs');
        body.textContent = '';
        for (const status of statuses) {
          const row = document.createElement('tr');
          cell(row, status.kb_id); cell(row, status.status);
          cell(row, status.observed_rev, 'rev'); cell(row, status.indexed_rev, 'rev');
          cell(row, `${status.dirty} ${status.dirty_paths.join(', ')}`); cell(row, status.active_jobs);
          cell(row, status.last_error);
          const action = cell(row, ''); const button = document.createElement('button');
          button.textContent = '增量重建';
          button.onclick = () => reindex(status.kb_id).catch(exc => { error.textContent = exc.message; });
          action.appendChild(button); body.appendChild(row);
        }
        const jobs = await request('/api/jobs?limit=100');
        const jobBody = document.getElementById('jobs'); jobBody.textContent = '';
        for (const job of jobs.jobs) {
          const row = document.createElement('tr');
          cell(row, job.job_id); cell(row, `${job.kb_id} / ${job.ref}`); cell(row, job.status);
          cell(row, `${job.attempt} / ${job.max_attempts}`); cell(row, job.source); cell(row, job.error);
          const action = cell(row, '');
          if (job.status === 'failed' || job.status === 'retry_wait') {
            const button = document.createElement('button'); button.textContent = '重试';
            button.onclick = () => retry(job.job_id).catch(exc => { error.textContent = exc.message; });
            action.appendChild(button);
          }
          jobBody.appendChild(row);
        }
        error.textContent = '';
      } catch (exc) { error.textContent = exc.message; }
    }
    refresh(); setInterval(refresh, 3000);
  </script>
</body>
</html>
"""


@mcp.custom_route("/api/kbs/{kb_id}/index-status", methods=["GET"])
async def api_index_status(request: Request) -> Response:
    """返回指定知识库的实时索引状态。"""
    try:
        kb_id = request.path_params["kb_id"]
        return JSONResponse(tools.kb_stat(load_registry(), kb_id))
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
        listing = tools.kb_list(load_registry())
        initial = json.dumps(listing["knowledge_bases"], ensure_ascii=False).replace("<", "\\u003c")
        return HTMLResponse(_INDEX_PAGE.replace("__KBS__", initial))
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        return _api_error(exc)


def serve(transport: str = "stdio", host: str = "127.0.0.1", port: int = 8787, watch: bool = False) -> None:
    """运行 MCP 服务，并按传输模式管理 AutomationService 生命周期。

    Args:
        transport: stdio、streamable-http 或 sse。
        host: HTTP 监听地址，默认仅回环地址。
        port: HTTP 监听端口。
        watch: stdio 下也启动 watcher 和后台索引；HTTP 模式始终启动。
    """
    managed = watch or transport != "stdio"
    if managed:
        automation.start()
    try:
        if transport == "stdio":
            mcp.run(transport="stdio")
        else:
            mcp.run(transport=transport, host=host, port=port)
    finally:
        if managed:
            automation.stop()

"""Git hooks：post-commit / post-merge 通知脚本的安装与模板渲染。"""

from __future__ import annotations

import shlex
import stat
from pathlib import Path

from ..common import resource_root
from ..config import RegistryContext

HOOK_FILES = ("post-commit", "post-merge")


def git_hooks_dir(repo: Path) -> Path:
    """直接解析 .git 目录或 gitdir 文件得到 hooks 目录，不依赖 git 命令。

    兼容普通仓库、submodule 的 ``.git`` 文件，以及 linked worktree 的
    ``commondir`` 指向；worktree 与主仓库共用同一 hooks 目录。

    Args:
        repo: 业务仓库根目录。

    Returns:
        实际的 hooks 目录，可能尚未创建。

    Raises:
        RuntimeError: 路径不是 Git 仓库或 .git 内容无法解析。
    """
    dotgit = repo / ".git"
    if dotgit.is_dir():
        git_dir = dotgit
    elif dotgit.is_file():
        content = dotgit.read_text(encoding="utf-8", errors="replace").strip()
        if not content.lower().startswith("gitdir:"):
            raise RuntimeError(f"无法解析 .git 文件：{dotgit}")
        target = Path(content.split(":", 1)[1].strip())
        git_dir = target if target.is_absolute() else (repo / target)
        git_dir = git_dir.resolve()
    else:
        raise RuntimeError(f"不是 Git 仓库：{repo}")

    commondir = git_dir / "commondir"
    if commondir.is_file():
        common = Path(commondir.read_text(encoding="utf-8", errors="replace").strip())
        git_dir = (common if common.is_absolute() else git_dir / common).resolve()
    return git_dir / "hooks"


def install_kb_hooks(ctx: RegistryContext, kb_id: str, url: str = "http://127.0.0.1:8787") -> dict:
    """把 post-commit 与 post-merge 通知脚本写入仓库 hooks 目录。

    脚本只发 HTTP 通知，不做 embedding；重复执行会覆盖同名脚本，幂等。

    Args:
        ctx: 注册表上下文，用于解析仓库路径。
        kb_id: 已注册的知识库标识。
        url: 常驻网关地址，仅接受 http:// 或 https://。

    Returns:
        包含 kb_id、url、hooks_dir 与已安装文件路径的字典。

    Raises:
        ValueError: URL 协议不受支持。
        KeyError: kb_id 未注册。
        FileNotFoundError: 找不到 hooks 模板。
        RuntimeError: 仓库不是 Git 仓库。
    """
    kb = ctx.kb(kb_id)
    url = url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url 必须是 http:// 或 https:// 地址")
    hooks_dir = git_hooks_dir(ctx.repo_path(kb))
    hooks_dir.mkdir(parents=True, exist_ok=True)
    content = render_hook_script(kb.kb_id, url)
    installed = []
    for name in HOOK_FILES:
        target = hooks_dir / name
        target.write_text(content, encoding="utf-8", newline="\n")
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        installed.append(str(target))
    return {"kb_id": kb.kb_id, "url": url, "hooks_dir": str(hooks_dir), "installed": installed}


def render_hook_script(kb_id: str, url: str) -> str:
    """渲染 post-commit 与 post-merge 共用的通知脚本。

    Args:
        kb_id: 目标知识库标识。
        url: 网关地址，调用方需先去除结尾斜杠。

    Returns:
        带 LF 换行、可直接写入 hooks 目录的脚本内容。

    Raises:
        FileNotFoundError: 找不到 hooks 模板。
    """
    template_path = resource_root() / "scripts" / "git_hooks" / "post-commit"
    if not template_path.exists():
        raise FileNotFoundError(f"找不到 hooks 模板：{template_path}")
    template = template_path.read_text(encoding="utf-8")
    return template.replace("__KB_ID__", shlex.quote(kb_id)).replace("__GATEWAY_URL__", shlex.quote(url))


def kb_hooks_template(ctx: RegistryContext, kb_id: str, url: str = "http://127.0.0.1:8787") -> dict:
    """返回 Git 通知脚本内容与目标路径，由客户端 Agent 在本地写入。

    工具本身不写文件：stdio 模式下客户端与服务同机，HTTP 模式下服务端路径
    对客户端无意义，因此只返回脚本与位置，让 Agent 写到自己的仓库。
    同机场景也可以直接调用 ``kb_register(install_hooks=true)`` 一步完成。

    Args:
        ctx: 注册表上下文，用于解析仓库路径。
        kb_id: 已注册的知识库标识。
        url: 常驻网关地址，仅接受 http:// 或 https://。

    Returns:
        包含仓库、hooks 目录、两份脚本内容、写入步骤与注意事项的字典。

    Raises:
        ValueError: URL 协议不受支持。
        KeyError: kb_id 未注册。
        FileNotFoundError: 找不到 hooks 模板。
        RuntimeError: 仓库不是 Git 仓库。
    """
    kb = ctx.kb(kb_id)
    url = url.rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("url 必须是 http:// 或 https:// 地址")
    repo = ctx.repo_path(kb)
    hooks_dir = git_hooks_dir(repo)
    content = render_hook_script(kb.kb_id, url)
    return {
        "kb_id": kb.kb_id,
        "url": url,
        "repo": str(repo),
        "hooks_dir": str(hooks_dir),
        "files": [
            {
                "name": name,
                "path": str(hooks_dir / name),
                "content": content,
                "newline": "LF",
            }
            for name in HOOK_FILES
        ],
        "steps": [
            "把 files[].content 以 UTF-8 无 BOM、LF 换行写入 files[].path；不要写入 CRLF，否则 #!/bin/sh 会失效",
            "Linux/macOS 执行 chmod +x post-commit post-merge；Windows 无需执行位，Git for Windows 直接解释 #!/bin/sh",
            f"也可在本机直接执行 CLI：kb-gateway hooks install --kb {kb.kb_id} --url {url}",
            "验证：git commit 后终端出现 [kb] 已异步入队 <sha>，通知失败不会阻塞提交",
        ],
        "notes": [
            "hook 只发 5 秒超时的 HTTP 通知，embedding 与 indexed_rev 由服务负责，通知失败由 15 分钟定时对账兜底",
            "worktree 与主仓库共享 hooks 目录，安装一次即可被所有 worktree 触发",
            "若 MCP 服务运行在另一台机器（HTTP 模式），hooks_dir 只是服务端视角；请在客户端仓库执行 git rev-parse --git-path hooks 得到本地路径",
        ],
    }

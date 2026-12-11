"""MCP 工具实现包：按功能拆分为 guides / hooks / register / status / search / read / reindex / write / blackboard。

对外统一从本包导入，保持 ``from kb_gateway import tool`` 的调用方式。
"""

from .blackboard import (
    kb_blackboard_inspect,
    kb_blackboard_lease,
    kb_blackboard_read,
    kb_blackboard_write,
)
from .guides import kb_init_guide
from .hooks import HOOK_FILES, git_hooks_dir, install_kb_hooks, kb_hooks_template, render_hook_script
from .read import kb_read
from .register import kb_register
from .reindex import kb_reindex
from .search import kb_search
from .status import kb_list, kb_stat
from .write import kb_write_candidate

__all__ = [
    "HOOK_FILES",
    "git_hooks_dir",
    "install_kb_hooks",
    "kb_blackboard_inspect",
    "kb_blackboard_lease",
    "kb_blackboard_read",
    "kb_blackboard_write",
    "kb_hooks_template",
    "kb_init_guide",
    "kb_list",
    "kb_read",
    "kb_register",
    "kb_reindex",
    "kb_search",
    "kb_stat",
    "kb_write_candidate",
    "render_hook_script",
]

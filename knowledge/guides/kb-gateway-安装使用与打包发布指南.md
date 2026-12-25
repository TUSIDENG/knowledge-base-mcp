---
title: kb-gateway 安装使用与打包发布指南
doc_type: guide
status: active
domain: [kb-gateway, packaging, distribution]
systems: [uv, wheel, pyinstaller, pypi, github-release]
owner: david
version: 1.1
---

# kb-gateway 安装使用与打包发布指南

本文说明 `kb-gateway` 的安装形态选择、首次配置、日常使用、升级卸载，以及维护者构建 GitHub Release 和未来发布 PyPI 的操作边界。

- **普通用户**：阅读第 1～4 节，按操作系统和安装形态使用。
- **项目维护者**：阅读第 5～8 节，执行构建、检查和发布。
- MCP 客户端接入不在本文展开，见 [Agent MCP 接入配置](agent-mcp-配置.md)。

## 1. 安装形态选择

`kb-gateway` 是 PyPI 分发名和命令名；Python 导入包名为 `kb_gateway`。wheel 文件名使用下划线是 Python 包名规范化结果，不代表另一个项目。

| 形态 | 适用对象 | 环境要求 | 主要特点 |
|---|---|---|---|
| GitHub Release 二进制 | 只想安装使用的用户 | 匹配的操作系统与 CPU 架构；无需 Python 和 uv | 包含命令行版；构建环境支持 tkinter 时还包含桌面版 |
| wheel | 需要 Python 工具链，或当前需要使用本地向量模型的用户 | Python ≥ 3.11，推荐 uv | 三平台共用同一个 wheel，依赖由安装器按当前平台解析 |
| 源码 | 开发、调试和贡献代码 | Git、Python ≥ 3.11、uv | 与仓库开发环境一致，可运行测试和可选依赖 |

选择建议：

1. 不希望安装 Python 时，选择匹配平台的二进制压缩包。
2. 已使用 uv，或需要 `local` 向量模型时，选择 wheel。
3. 修改代码或排查构建问题时，使用源码安装。
4. sdist 是源码分发与审计格式，不是普通用户的首选安装入口。

## 2. 安装

### 2.1 安装 GitHub Release 二进制

1. 从项目 GitHub Release 下载匹配平台的压缩包及对应 `.sha256` 文件。
2. 核对 SHA256 后完整解压，保留目录内的动态库和资源文件。
3. 进入解压后的 `kb-gateway` 目录，验证命令行程序：

```powershell
# Windows
.\kb-gateway.exe --help

# 构建产物包含桌面版时，也可双击或在终端启动
.\kb-gateway-desktop.exe
```

```bash
# macOS / Linux
./kb-gateway --help
./kb-gateway-desktop  # 仅构建产物包含桌面版时存在
```

注意事项：

- PyInstaller 使用 **onedir**，不能只复制 exe 或 ELF 启动文件而丢弃同目录依赖。
- Windows 使用 `.zip`；macOS 和 Linux 使用带平台标识的 `.tar.gz`。
- macOS 未签名产物如被隔离属性阻止，可对解压后的目录执行 `xattr -dr com.apple.quarantine /path/to/kb-gateway`。
- Linux 产物要求 glibc ≥ 2.35；实际兼容性还受构建机系统影响。
- 解压后约 350～450 MB 属于正常范围，主要来自 LanceDB 原生扩展和 pyarrow。
- 冻结版不包含本地机器学习依赖，向量模型只能使用 `builtin` 或 `online`；需要 `local` 时改用 wheel 或源码安装。

### 2.2 安装 wheel

从本地构建产物安装时，将示例版本替换为实际版本：

```powershell
uv tool install dist/kb_gateway-0.2.0-py3-none-any.whl
kb-gateway --help
```

未来发布到 PyPI 后，可直接安装：

```powershell
uv tool install kb-gateway
```

当前版本需要 `local` 向量模型时，手动安装带可选依赖的 PyPI 包：

```powershell
uv tool install "kb-gateway[local-models]"
```

不使用线上模型或本地模型时，不要安装 `local-models`，避免引入不必要的机器学习依赖。

> 规划行为（P5）：Web 模型管理实现后，用户可以先安装基础 wheel，再在首次通过 Web 启动本地模型时由页面触发可选运行时安装和模型下载，无需预先手动执行上述命令。当前仓库尚未实现这条 Web 自动安装链路，因此现阶段仍以手动安装为准；冻结二进制目前也只支持 `builtin` 和 `online`。

如果安装后找不到 `kb-gateway`，执行 `uv tool update-shell` 并重开终端，或检查 uv 输出中的工具 bin 目录是否已加入 `PATH`。

### 2.3 源码开发安装

在仓库根目录执行：

```powershell
uv sync
Copy-Item config/kb_registry.example.yaml config/kb_registry.yaml
uv run kb-gateway --help
```

macOS 和 Linux 用 `cp` 代替 `Copy-Item`。注册表中的仓库路径需要按实际环境修改，本地 `config/kb_registry.yaml` 不提交 Git。

仅在准备使用本地向量模型时执行：

```powershell
uv sync --extra local-models
```

## 3. 首次配置与日常使用

### 3.1 初始化注册表

wheel 和二进制安装均可使用内置模板初始化：

```powershell
kb-gateway init
```

默认生成程序目录下的 `config/kb_registry.yaml`（源码运行为仓库根，打包运行为可执行文件同级）；程序目录不可写时退回 `~/.kb-gateway/kb_registry.yaml`，不需要管理员权限。已有文件时命令会拒绝覆盖；`--force` 会覆盖现有注册表，使用前必须确认不再需要原配置。

也可以显式指定路径：

```powershell
kb-gateway init --config /path/to/kb_registry.yaml
```

模板中的 `knowledge_bases` 初始为空，需要注册实际知识库。以下示例使用外部知识库，路径和标识需替换：

```powershell
kb-gateway kb add --id demo --source-type external --repo /path/to/kb-demo --knowledge-root knowledge
kb-gateway reindex --kb demo --full
kb-gateway list --prefixes
```

本项目自身的内嵌知识库配置可参考仓库中的 `config/kb_registry.example.yaml`。

### 3.2 启动服务

```powershell
kb-gateway serve --transport streamable-http --host 127.0.0.1 --port 8787
```

启动后：

- MCP 端点：`http://127.0.0.1:8787/mcp`
- Web 索引状态：`http://127.0.0.1:8787/`
- HTTP 模式默认启动 watcher、后台队列消费者和定时对账。
- stdio 模式由 MCP 客户端拉起进程；需要后台索引时追加 `--watch`。

使用二进制时，把上述命令中的 `kb-gateway` 换成解压目录内的可执行文件路径。

桌面版提供注册表选择、服务启停、Web 面板入口、Git hooks 安装和登录自启；各知识库的索引状态（文档数、分块数、索引版本、未提交路径、任务队列）在 Web 面板查看。关闭桌面窗口不会自动停止已启动的 MCP 服务；需要停止时使用桌面版的“停止 MCP 服务”。

### 3.3 配置与数据位置

| 项目 | 默认位置或来源 |
|---|---|
| 注册表 | `KB_CONFIG`、`--config`，否则为程序目录下的 `config/kb_registry.yaml`；程序目录不可写时退回 `~/.kb-gateway/kb_registry.yaml` |
| LanceDB 与 SQLite | 注册表 `storage` 配置；内置模板使用程序目录下的 `.kb-data/`（退回用户目录时为 `~/.kb-gateway/.kb-data/`） |
| 桌面版 PID 与日志 | `~/.kb-gateway/desktop/` |
| 线上向量模型密钥 | 注册表 `secret_ref` 指向的环境变量，例如 `KB_EMBEDDING_KEY` |

注册表和索引数据都在安装包外。升级或替换程序目录时仍应备份注册表，并避免把真实注册表或密钥提交到 Git。

### 3.4 向量表维护

LanceDB 每次写入都会生成新的 fragment 和版本，删除的旧文件只有在 compaction 之后才会真正回收。网关的处理方式是：**索引收尾只把维护排入后台队列，不在索引线程里直接执行**。

```yaml
maintenance:
  optimize: true            # 关闭后索引收尾不再排维护任务
  retention_days: 7         # 历史版本保留天数；0 表示只保留最新版本
```

- 触发条件：本轮索引确实写入过向量（新增、更新或删除），且 `maintenance.optimize` 为真。
- 执行方式：`maintenance` 类型的任务由 `serve` 启动的后台 worker 执行，Web 索引状态页的“最近任务”可以看到排队与结果；同一知识库已有排队任务时不会重复入队。
- 保留期按**版本年龄**计算：`retention_days: 7` 意味着 7 天内产生的旧版本仍占磁盘；需要立刻瘦身时把保留期设为 `0`。
- `retention_days: 0` 会删除除最新版本外的全部历史版本，**放弃时间旅行**，并要求此时没有其他进程读取旧版本，建议先停止服务。

手动执行一次维护（同步执行，适合首次收敛历史文件或排查问题）：

```powershell
kb-gateway optimize --kb demo --retention-days 0
kb-gateway optimize --all
```

命令输出每个知识库的 `text` / `image` 两张表状态：`optimized` 表示已合并并清理，`missing` 表示该表尚不存在，`error` 表示失败原因。

## 4. 升级与卸载

### 4.1 wheel

从 PyPI 安装的工具可执行：

```powershell
uv tool upgrade kb-gateway
```

从新构建的本地 wheel 升级时，将版本替换为目标版本：

```powershell
uv tool install --force dist/kb_gateway-0.1.1-py3-none-any.whl
```

卸载：

```powershell
uv tool uninstall kb-gateway
```

卸载工具不会自动删除程序目录下的注册表、`.kb-data/` 索引数据，以及 `~/.kb-gateway/desktop/` 下的日志；是否保留由用户决定。

### 4.2 二进制

1. 在桌面版停止 MCP 服务，或结束正在运行的相关进程。
2. 备份注册表等个人配置。
3. 下载并完整解压新版本，使用新目录替换旧程序目录。
4. 保留原目录中的个人配置时需谨慎核对路径；注册表与索引数据默认就在程序目录（`config/` 与 `.kb-data/`），换目录前请连同它们一起迁移，或改用 `KB_CONFIG` 指向外部配置。
5. 删除程序目录前先备份 `config/kb_registry.yaml` 与 `.kb-data/`，桌面版日志仍在 `~/.kb-gateway/desktop/`。

### 4.3 源码

```powershell
git pull
uv sync
```

如果仍使用本地模型，继续附加 `--extra local-models`。依赖锁文件变化后不要跳过 `uv sync`。

## 5. 维护者构建产物

### 5.1 构建前检查

```powershell
uv run pytest
```

发布新版本前还需：

1. 更新 `pyproject.toml` 的 `project.version`。
2. 执行 `uv lock`，同步锁文件中的项目版本和依赖元数据。
3. 检查变更、文档和 Git 状态，不提交真实注册表、API Token 或本机临时文件。
4. 清理或隔离旧构建产物，避免把其他版本的文件误传到发布渠道。

### 5.2 构建 wheel 与 sdist

```powershell
uv build --out-dir dist
```

默认同时生成：

```text
dist/kb_gateway-<版本>-py3-none-any.whl
dist/kb_gateway-<版本>.tar.gz
```

当前 wheel 是纯 Python 的 `py3-none-any`，但运行依赖可能包含平台相关的原生扩展，安装器会按目标系统选择对应依赖。

只需要 wheel 时可执行：

```powershell
uv build --wheel --out-dir dist
```

### 5.3 构建跨平台二进制

在目标操作系统上执行：

```powershell
uv run --no-project python packaging/build.py --python 3.12
```

完整脚本会依次：

1. 构建当前版本 wheel。
2. 按 `uv.lock` 导出运行时依赖并创建隔离构建环境。
3. 安装 wheel 与 PyInstaller。
4. 构建命令行版，并在 tkinter 可用时构建桌面版。
5. 默认执行 `--help` 和只读 `list` 冒烟测试。
6. 生成平台压缩包与 SHA256 文件。

PyInstaller **不能交叉编译**，Windows、macOS 和 Linux 必须分别在目标系统构建；CPU 架构也要匹配。`--skip-smoke` 只用于明确需要跳过验证的构建场景，不应作为正式发布的默认选项。

### 5.4 识别产物与发布渠道

| 产物 | 用途 | 发布渠道 |
|---|---|---|
| `kb_gateway-<版本>-py3-none-any.whl` | Python 安装包 | PyPI、私有 Python 索引或本地安装 |
| `kb_gateway-<版本>.tar.gz` | sdist 源码分发包 | PyPI 或私有 Python 索引 |
| `kb-gateway-<版本>-windows-x64.zip` | Windows 冻结版 | GitHub Release |
| `kb-gateway-<版本>-<平台>.tar.gz` | macOS / Linux 冻结版 | GitHub Release |
| 平台压缩包对应的 `.sha256` | 完整性校验 | 与平台压缩包一起发布 |
| `dist/kb-gateway/` | PyInstaller onedir 中间目录 | 不直接上传，先压缩并校验 |

同名但命名不同的两类 `.tar.gz` 不应混淆：`kb_gateway-<版本>.tar.gz` 是 sdist；带 `macos-*` 或 `linux-*` 平台标识的 `kb-gateway-*.tar.gz` 是 PyInstaller 二进制包。

仓库的 `.github/workflows/release.yml` 在推送 `v*` 标签时构建 windows-x64、macos-arm64、macos-x64 和 linux-x64 产物并上传到 GitHub Release。该工作流目前**不发布 PyPI**。

发版前先确认工作区干净，再推主分支和标签：

```powershell
git tag -a v0.2.0 -m "v0.2.0"
git push origin main
git push origin v0.2.0
```

`verify-version` 这一步会比对标签去掉 `v` 前缀后的值与 `pyproject.toml` 的 `version`，不一致时直接终止，不会产出错版本产物；手动 `workflow_dispatch` 触发时跳过该步，只跑构建。

## 6. 未来发布到 PyPI

PyPI 允许只上传 wheel，但正式发布建议同时上传 wheel 与 sdist：wheel 提供直接安装体验，sdist 保留源码审计和下游构建入口。

以下示例以 `0.2.0` 为例，执行前替换为实际版本，并确认文件确实存在：

```powershell
uv build --out-dir dist
uvx twine check dist/kb_gateway-0.2.0-py3-none-any.whl dist/kb_gateway-0.2.0.tar.gz
uvx twine upload dist/kb_gateway-0.2.0-py3-none-any.whl dist/kb_gateway-0.2.0.tar.gz
```

上传使用 PyPI API Token：用户名是 `__token__`，密码是以 `pypi-` 开头的 Token。不要把 Token 写入 `pyproject.toml`、脚本、文档或 Git。

发布边界：

- **只上传当前版本的 `.whl` 和 sdist `.tar.gz`。**
- 不要对现有 `dist/*` 直接执行 `twine upload`，其中还包含 PyInstaller 压缩包、校验文件和目录。
- PyInstaller 的 `.zip`、平台 `.tar.gz`、`.sha256` 和可执行程序不属于 PyPI 上传内容。
- PyPI 同一个版本的同一文件发布后不能覆盖；发现错误时提升版本并重新构建。
- 内部版本不能公开时，使用私有 Python 包索引或直接分发 wheel，不要上传到公共 PyPI。

## 7. 发布检查清单

- [ ] `pyproject.toml` 版本已更新，`uv.lock` 已同步。
- [ ] 测试通过，构建和运行说明与当前行为一致。
- [ ] wheel 安装后能执行 `kb-gateway --help`。
- [ ] 二进制已在目标平台通过默认冒烟测试。
- [ ] GitHub Release 只接收平台压缩包和对应 SHA256。
- [ ] PyPI 只接收 wheel 与 sdist，且 `twine check` 通过。
- [ ] 未混入真实注册表、密钥、旧版本或无关构建产物。
- [ ] 发布标签、项目版本和压缩包版本一致（`verify-version` 会在 CI 中强制校验标签与 `pyproject.toml`）。

## 8. 常见问题

| 现象 | 检查与处理 |
|---|---|
| 安装后找不到 `kb-gateway` | 执行 `uv tool update-shell` 并重开终端；检查 uv 工具 bin 目录的 `PATH` 配置 |
| 提示注册表不存在 | 执行 `kb-gateway init`，或通过 `--config` / `KB_CONFIG` 指向已有文件 |
| 执行 `init` 提示文件已存在 | 不要直接用 `--force`；先备份并确认是否需要覆盖 |
| 桌面程序不存在 | 构建 Python 缺少 tkinter 时会自动跳过桌面版，命令行版不受影响 |
| Web 页面是否可以安装本地向量模型 | 这是 P5 规划能力：首次启动本地模型时自动安装可选运行时并下载模型；当前版本仍需手动安装 `local-models` |
| 冻结版无法使用 `local` 模型 | 当前需改用 wheel 或源码安装，并安装 `local-models` 可选依赖 |
| macOS 阻止未签名程序 | 核对来源和校验值后，移除解压目录的 quarantine 属性 |
| Linux 启动时报 glibc 版本错误 | 使用满足 glibc ≥ 2.35 的系统，或在目标系统重新构建 |
| 本机 MCP 请求经过代理或出现 502 | 设置 `NO_PROXY=127.0.0.1,localhost`，详见 Agent MCP 接入配置 |
| 不确定某个 `.tar.gz` 是否可上传 PyPI | 看文件名：无平台标识的 `kb_gateway-<版本>.tar.gz` 才是 sdist |

## 9. 相关入口

- [README 快速开始与打包概览](../../README.md)
- [Agent MCP 接入配置](agent-mcp-配置.md)
- [多 Agent 共享知识库架构](../spec/01-多Agent共享知识库架构.md)
- [PyInstaller 构建脚本](../../packaging/build.py)
- [GitHub Release 工作流](../../.github/workflows/release.yml)

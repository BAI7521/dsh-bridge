# dsh-bridge —— 让 Gemini / Antigravity 调用 DeepSeek Harness 干活

自建的 Antigravity 插件 + 本地 MCP 服务：Antigravity（Gemini）当主控，把重体力活通过 MCP 交给本地
`dsh`（DeepSeek Harness）的 headless 模式执行，结构化结果回到 Gemini 的上下文里。

三个工具、后台任务、实时进度、工作区白名单。参考了 `agy-context-dashboard`、`multi-agent-orchestrator`、
`antigravity2-cn` 三个仓库的做法，代码重写，不动 Antigravity 的 `app.asar`。

## 为什么不能直接 `dsh headless "任务"`

- 一次只跑一个任务、输出给终端看，Gemini 拿不到结构化的结论/产物/用量；
- Antigravity 调 MCP 工具有 RPC 超时（约 180 秒），长任务必须「先拿 job_id 再轮询」；
- 需要把 dsh 的 NDJSON 事件流翻译成 `{status, summary, artifacts, usage, logs_tail}`；
- 需要工作区白名单，防止模型把文件写到任意路径。

## 工具

| 工具 | 作用 | 参数 |
| --- | --- | --- |
| `dsh_health` | 启动器、版本、profile 是否就绪且**可写**、白名单、模型档位；`available` 三项全过才为真 | 无 |
| `dsh_run` | 派发任务；超过 `wait_sec` 转后台并返回 `job_id` | `task`, `workspace_dir?`, `model_tier?`, `wait_sec?`, `timeout_sec?`, `session_id?` |
| `dsh_job` | 查询 / 长轮询 / 取消后台任务；运行中返回最近 tool 事件 | `job_id?`, `wait_sec?`, `cancel?` |

- `session_id` 传上次返回的 `trajectory_id` 即续跑同一会话（内部映射 `dsh --session-id`，cwd 必须一致）。
  只接受 `[A-Za-z0-9][A-Za-z0-9._-]*`，因为它最终会进 `cmd.exe`。
- `model_tier`：`flash`（默认，日常批处理）/ `reasoner`（根因分析、架构推演）。
- 运行中的 job 会带 `progress: {elapsed_sec, tool_events, last_text}`，用来区分「在干活」和「卡死」。
- 超时返回的 `status="timeout"` 仍带已解析出的 `trajectory_id`、部分 `usage` 和 `logs_tail`。

## 目录

```
dsh-gemini-bridge/
├── plugin/
│   ├── plugin.json            # Antigravity 插件清单
│   └── rules/AGENTS.md        # 编排守则（宿主只加载 rules/ 下的规则）
├── server/dsh_bridge/         # MCP 服务（Python stdio）
│   ├── config.py              # 环境变量、白名单、session id 校验
│   ├── patch.py               # 生成 dsh --patch 覆盖层（拒绝换行注入）
│   ├── runner.py              # 拉起 dsh、事件流解析、进度、超时杀树、退出清理
│   ├── jobs.py                # 后台任务登记与长轮询
│   └── server.py              # MCP 工具
├── tests/
│   ├── test_units.py          # 17 个纯单元测试，不需要 dsh
│   └── smoke.py               # 真实 MCP 客户端握手 + 健康检查 + 可选派发任务
├── install.ps1                # 部署插件 + venv + 配置（幂等，带备份）
├── uninstall.ps1              # 反向清理
└── pack.ps1                   # 打发布包
```

## 安装

```powershell
# 预演
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -WhatIf

# 正式安装
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -WorkspaceRoot "C:\Users\me\code"
```

install.ps1 做七件事：

1. 把插件与服务复制到 `~/.gemini/config/plugins/dsh-bridge/`（原地更新，保留已有 `.venv`）；
2. 在**插件目录里**建 `.venv` 并装 `mcp`（先只用 wheel，失败再回退源码包）；
3. 写插件自己的 `plugins/dsh-bridge/mcp_config.json`——服务生命周期跟插件启用/停用绑定，
   不再污染全局配置；重复安装会保留你改过的 env（只有 `PYTHONPATH`/`DSH_BIN`/白名单会被刷新）；
4. 往 `~/.gemini/config/config.json` 的 `plugins` 加 `dsh-bridge: {enabled: true}`；
5. 如果旧版本在全局 `mcp_config.json` 里留过 `dsh-bridge` 条目，**移除**它（加 `-GlobalMcp`
   则改为合并写入，用于宿主不认插件级 MCP 配置的情况）；
6. 备份都落在 `~/.gemini/config/.dsh-bridge-backups/<时间戳>/`，**不在 `plugins/` 下**，
   避免宿主把备份目录当成同名插件；
7. JSON 全部以 **UTF-8 无 BOM** 写入（`[System.IO.File]::WriteAllText` + `UTF8Encoding($false)`），
   Windows PowerShell 5.1 的 `Set-Content -Encoding UTF8` 不会带 BOM。

装完**完全退出 Antigravity 再打开**，Additional Options (...) > MCP Servers 里应能看到 `dsh-bridge`。

## 配置（插件 `mcp_config.json` 的 env）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PYTHONPATH` | `<插件目录>\server` | 安装脚本写入 |
| `DSH_BIN` | `dsh.cmd` | dsh 启动器；`.cmd` 会自动经 cmd.exe 包装 |
| `DSH_BRIDGE_PROFILE` | `headless` | 调用的 dsh profile |
| `DSH_BRIDGE_ALLOWED_ROOTS` | 安装时指定 | 允许的工作区根，分号分隔 |
| `DSH_BRIDGE_PROVIDER` | `deepseek-official` | patch 里 `agent-default-model` 的 provider |
| `DSH_BRIDGE_MODEL_FLASH` | `deepseek-flash` | `model_tier="flash"` 的模型 |
| `DSH_BRIDGE_MODEL_REASONER` | `deepseek-v4-pro` | `model_tier="reasoner"` 的模型 |
| `DSH_BRIDGE_APPROVAL_POLICY` | `never` | 无人值守用 `never` |
| `DSH_BRIDGE_DEFAULT_TIMEOUT` | `600` | 单任务超时（秒） |
| `DSH_BRIDGE_MAX_WAIT` | `120` | 单次工具调用同步等待上限（低于 Antigravity 的 RPC 上限） |
| `DSH_BRIDGE_MAX_CONCURRENCY` | `2` | 并发 dsh 任务数 |
| `DSH_BRIDGE_TRACK_ARTIFACTS` | `1` | 设为 `0` 关闭产物扫描（大仓库/并发同目录时更省事） |

桥接专用变量都用 `DSH_BRIDGE_` 前缀：`DSH_PROFILE` / `DSH_HOME` 是 dsh 自己读的，复用会把宿主环境
（比如 `DSH_PROFILE=desktop`）误当成 worker 的 profile。

> 这些值由 MCP 宿主在启动服务时固定，改完要重启 Antigravity 才生效。

## 三个踩过的坑（都已在代码里处理）

1. **venv 不能建在 DSH 工作区里**。工作区内的可执行文件被限制在工作区内，venv 建在仓库里时
   MCP 服务无法写 `~/.dsh`，dsh 启动即报
   `EPERM: operation not permitted, open '...\profiles\headless\cordis.yml'`。
   install.ps1 因此把 venv 放在插件目录；`dsh_health.profile_writable` 可直接自检。
2. **`--patch` 必须同时声明 permission preset**。dsh 拿组合出的 sandbox/approval 默认值匹配 preset，
   approval 固定 `never` 后没有 preset 匹配，权限服务会失败：
   `permission: composed sandbox and approval defaults match no preset`。
   `patch.py` 显式声明 `bridge-unattended`（`sandbox: workspace-write` + 与 approval 一致）。
3. **`.ps1` 启动器不能被子进程直接执行**。`Get-Command dsh` 在 PowerShell 里返回 `dsh.ps1`，
   装进 MCP 配置后服务起不来；install.ps1 与 `resolve_dsh()` 都优先换成同目录的 `dsh.cmd`。

## 自检

```powershell
# 纯单元测试（不需要 dsh）
python -m unittest discover -s tests -v

# 装好之后：照插件配置拉起服务，验证宿主会拿到什么
python .\tests\verify_install.py --run

# 开发期直接跑仓库里的副本（不依赖安装）
$env:DSH_BRIDGE_PYTHON = "<venv>\Scripts\python.exe"
& $env:DSH_BRIDGE_PYTHON .\tests\smoke.py --run
```

通过输出示例：

```
tools: ['dsh_health', 'dsh_job', 'dsh_run']
dsh_health: {..., 'profile_writable': {'ok': True}, 'version': '0.1.7-rc.2', 'available': True}
dsh_run: {'status': 'success', 'summary': 'BRIDGE-OK', 'usage': {...}}
PASS (task delegated)
```

## 打包发布

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\pack.ps1
```

产物在 `dist/`：`dsh-bridge-<版本>.zip`（版本号取自 `plugin/plugin.json`）与 `SHA256SUMS.txt`。
包里只有运行所需文件，不含 `.venv`、`__pycache__`。拿到包的人解压后：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\dsh-bridge-0.1.1\install.ps1 -WorkspaceRoot "C:\Users\me\code"
```

## 安全边界

- `workspace_dir` 必须落在 `DSH_BRIDGE_ALLOWED_ROOTS` 内（`resolve()` + `is_relative_to`），否则拒绝，
  连子进程都不启动。
- 补丁里的 provider/model/sandbox/approval 全部经 `_scalar` 校验：拒绝空值和含控制字符/换行的值，
  非平凡值一律加引号，所以 `model_tier` 无法注入额外 patch 条目。
- `session_id` 走白名单正则，阻断 `cmd.exe` 元字符（`& | ^ %` 等）。
- 服务退出（含宿主直接关管道）时 `atexit` 清理所有仍在跑的 dsh 进程树；POSIX 用 `killpg`。
- 不解析 `~/.dsh` 的会话日志：`session_id` 原样传给 `dsh --session-id`。

## 变更记录

- **0.1.3**：`install.ps1` 把「清理 0.1.1 残留单文件」挪到建目录之前，从 0.1.1 升级也不再报错；
  新增 `tests/verify_install.py`，直接按插件 `mcp_config.json` 里记录的命令/环境拉起服务自检
  （与宿主启动方式一致）。
- **0.1.2**：修 `install.ps1` 全新安装不创建 `server\dsh_bridge\` 目录（0.1.1 会把多个 `.py`
  覆盖成同名单文件，导致 `No module named dsh_bridge`）；`probe_version()` 超时先杀子进程，
  避免 Windows 清理临时目录抛 `PermissionError`；`dsh_run` 在入队前同步校验 `session_id` 与
  patch 参数（坏参数不再留下 failed job）；修 `dsh_health` docstring 里的一处乱码。
- **0.1.1**：`available` 三重校验、`rules/AGENTS.md`、插件级 `mcp_config.json`、备份移出
  `plugins/`、UTF-8 无 BOM 写 JSON、YAML/`session_id` 注入拦截、退出清理、超时回收部分结果、
  运行中 `progress`、17 个单测。

> Antigravity 会自动发现 `plugins/` 下的插件并默认启用，所以 `config.json` 的开关只是显式化；
> 插件级 `mcp_config.json` 与 `rules/AGENTS.md` 都是官方标准路径，无需改全局配置。
> `-GlobalMcp` 仅作为宿主不读插件级配置时的兜底。

## 与三个参考仓库的取舍

| 参考 | 借鉴 | 没有沿用 |
| --- | --- | --- |
| `multi-agent-orchestrator` | 后台 job + 轮询、白名单、patch 选模型、`rules/AGENTS.md` 布局 | 不绑 Codex、不做双路由、不解析会话历史 |
| `agy-context-dashboard` | 插件目录布局、`config.json` 的 `plugins` 开关 | 不做统计仪表盘、不改宿主、不碰调试端口 |
| `antigravity2-cn` | 安装脚本的幂等与备份 | 完全不动 `app.asar` |

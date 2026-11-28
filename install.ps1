<#
.SYNOPSIS
    安装 dsh-bridge：把插件与 MCP 服务部署到 ~/.gemini/config/plugins/dsh-bridge 并启用。

.DESCRIPTION
    幂等：重复执行只更新，保留已有 venv 与你在 mcp_config.json 里改过的 env。
    被改写的配置先备份到 ~/.gemini/config/.dsh-bridge-backups/<时间戳>/（不在 plugins/ 下，
    避免宿主把备份目录也当成插件而重名冲突）。所有 JSON 以 UTF-8 无 BOM 写入。

    MCP 服务默认写进插件自己的 mcp_config.json，与插件启用/停用绑定；
    加 -GlobalMcp 才会合并进全局 ~/.gemini/config/mcp_config.json。

    虚拟环境必须放在工作区之外（默认在插件目录里）：DSH 会把工作区内的可执行文件限制在
    工作区内，venv 建在仓库里会让 MCP 服务写不了 ~/.dsh，dsh 启动就报 EPERM。

.PARAMETER WorkspaceRoot
    允许 dsh worker 操作的工作区根（写进 DSH_BRIDGE_ALLOWED_ROOTS，可多个，分号分隔）。

.PARAMETER DshBin
    dsh 启动器路径，默认从 PATH 找 dsh.cmd。

.PARAMETER GlobalMcp
    同时把服务合并进全局 mcp_config.json（宿主不识别插件级 MCP 配置时用）。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -WhatIf
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -WorkspaceRoot "C:\Users\me\code"
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string] $WorkspaceRoot = (Get-Location).Path,
    [string] $Python = "",
    [string] $DshBin = "",
    [switch] $GlobalMcp
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$geminiDir = Join-Path $env:USERPROFILE '.gemini\config'
$pluginRoot = Join-Path $geminiDir 'plugins\dsh-bridge'
$backupRoot = Join-Path $geminiDir '.dsh-bridge-backups'
$serverDir = Join-Path $pluginRoot 'server'
$venvDir = Join-Path $pluginRoot '.venv'
$venvPython = Join-Path $venvDir 'Scripts\python.exe'
$configPath = Join-Path $geminiDir 'config.json'
$globalMcpPath = Join-Path $geminiDir 'mcp_config.json'
$pluginMcpPath = Join-Path $pluginRoot 'mcp_config.json'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'

function Write-Step([string] $message) { Write-Host "[dsh-bridge] $message" }

function Read-Json([string] $path) {
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $raw = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    return $raw | ConvertFrom-Json
}

function Write-Json([string] $path, $object) {
    $json = $object | ConvertTo-Json -Depth 20
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($path, $json, $utf8)
}

function Backup-File([string] $path) {
    if (-not (Test-Path -LiteralPath $path)) { return }
    if (-not (Test-Path -LiteralPath $backupRoot)) {
        New-Item -ItemType Directory -Force -Path $backupRoot | Out-Null
    }
    $target = Join-Path (Join-Path $backupRoot $stamp) (Split-Path -Leaf $path)
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
    Copy-Item -LiteralPath $path -Destination $target -Force
    Write-Step "backup: $target"
}

# --- 1. 解析 dsh ------------------------------------------------------------
if (-not $DshBin) {
    $cmd = Get-Command dsh -ErrorAction SilentlyContinue
    if ($cmd) { $DshBin = $cmd.Source }
}
if (-not $DshBin) { throw "找不到 dsh，请用 -DshBin 指定 dsh.cmd 的绝对路径。" }
if ($DshBin -like '*.ps1') {
    $cmdShim = [System.IO.Path]::ChangeExtension($DshBin, '.cmd')
    if (Test-Path -LiteralPath $cmdShim) { $DshBin = $cmdShim }
    else { throw "请把 -DshBin 指向 dsh.cmd（当前是 $DshBin，MCP 服务无法直接启动 .ps1）" }
}
Write-Step "dsh: $DshBin"

if (-not $Python) {
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCmd) { throw "找不到 python，请用 -Python 指定解释器路径。" }
    $Python = $pythonCmd.Source
}

# --- 2. 部署插件与服务代码（原地更新，保留 venv） --------------------------
if ($PSCmdlet.ShouldProcess($pluginRoot, 'deploy plugin')) {
    $packageDir = Join-Path $serverDir 'dsh_bridge'
    # 0.1.1 的 bug 曾把多个 .py 覆盖成同名单文件；必须在建目录之前清掉。
    if (Test-Path -LiteralPath $packageDir -PathType Leaf) { Remove-Item -LiteralPath $packageDir -Force }
    New-Item -ItemType Directory -Force -Path (Join-Path $pluginRoot 'rules'), $packageDir | Out-Null
    Copy-Item -LiteralPath (Join-Path $root 'plugin\plugin.json') -Destination $pluginRoot -Force
    Copy-Item -LiteralPath (Join-Path $root 'plugin\rules\AGENTS.md') -Destination (Join-Path $pluginRoot 'rules') -Force
    # 旧版本把守则放在插件根目录，宿主不会加载；升级时清掉，避免两份规则并存。
    $legacyAgents = Join-Path $pluginRoot 'AGENTS.md'
    if (Test-Path -LiteralPath $legacyAgents) { Remove-Item -LiteralPath $legacyAgents -Force }
    Get-ChildItem -LiteralPath (Join-Path $root 'server\dsh_bridge') -Filter '*.py' -File |
        Copy-Item -Destination $packageDir -Force
    Write-Step "plugin: $pluginRoot"
}

# --- 3. 虚拟环境与依赖（必须放在工作区之外） ------------------------------
if (-not (Test-Path -LiteralPath $venvPython)) {
    if ($PSCmdlet.ShouldProcess($venvDir, 'python -m venv')) {
        & $Python -m venv $venvDir
        if ($LASTEXITCODE -ne 0) { throw "创建 venv 失败（退出码 $LASTEXITCODE）" }
    }
}
if ($PSCmdlet.ShouldProcess($serverDir, 'pip install mcp')) {
    & $venvPython -m pip install --disable-pip-version-check -q --only-binary :all: "mcp>=1.9.0"
    if ($LASTEXITCODE -ne 0) {
        Write-Step "只用 wheel 安装失败，回退到允许源码包"
        & $venvPython -m pip install --disable-pip-version-check -q "mcp>=1.9.0"
        if ($LASTEXITCODE -ne 0) { throw "安装 mcp 依赖失败（退出码 $LASTEXITCODE）" }
    }
    Write-Step "dependencies: ok"
}

# --- 4. 插件自己的 MCP 配置（与插件生命周期绑定） ------------------------
if ($PSCmdlet.ShouldProcess($pluginMcpPath, 'write plugin mcp_config.json')) {
    $existing = Read-Json $pluginMcpPath
    $envMap = [ordered]@{}
    if ($existing -and $existing.mcpServers -and $existing.mcpServers.'dsh-bridge' -and $existing.mcpServers.'dsh-bridge'.env) {
        foreach ($property in $existing.mcpServers.'dsh-bridge'.env.PSObject.Properties) {
            $envMap[$property.Name] = $property.Value
        }
    }
    $defaults = [ordered]@{
        DSH_BIN                    = $DshBin
        DSH_BRIDGE_PROFILE         = 'headless'
        DSH_BRIDGE_ALLOWED_ROOTS   = $WorkspaceRoot
        DSH_BRIDGE_APPROVAL_POLICY = 'never'
        DSH_BRIDGE_DEFAULT_TIMEOUT = '600'
        DSH_BRIDGE_MAX_WAIT        = '120'
        DSH_BRIDGE_MAX_CONCURRENCY = '2'
    }
    foreach ($key in $defaults.Keys) {
        if (-not $envMap.Contains($key)) { $envMap[$key] = $defaults[$key] }
    }
    # 机器相关，始终指向本次安装的位置。
    $envMap['PYTHONPATH'] = $serverDir
    $envMap['DSH_BIN'] = $DshBin
    $envMap['DSH_BRIDGE_ALLOWED_ROOTS'] = $WorkspaceRoot

    $server = [ordered]@{
        command = $venvPython
        args    = @('-m', 'dsh_bridge.server')
        env     = $envMap
    }
    Backup-File $pluginMcpPath
    Write-Json $pluginMcpPath ([ordered]@{ mcpServers = [ordered]@{ 'dsh-bridge' = $server } })
    Write-Step "plugin mcp_config: $pluginMcpPath"
}

# --- 5. 在 Antigravity 的 config.json 里启用插件 --------------------------
if ($PSCmdlet.ShouldProcess($configPath, 'enable plugin')) {
    $config = Read-Json $configPath
    if ($null -eq $config) { $config = [pscustomobject]@{} }
    if (-not $config.PSObject.Properties['plugins']) {
        $config | Add-Member -NotePropertyName plugins -NotePropertyValue ([pscustomobject]@{})
    }
    $entry = [pscustomobject]@{ enabled = $true }
    if ($config.plugins.PSObject.Properties['dsh-bridge']) {
        $config.plugins.'dsh-bridge' = $entry
    } else {
        $config.plugins | Add-Member -NotePropertyName 'dsh-bridge' -NotePropertyValue $entry
    }
    Backup-File $configPath
    Write-Json $configPath $config
    Write-Step "enabled in config.json"
}

# --- 6. 全局 MCP 配置：默认清理旧版本留下的条目 --------------------------
$global = Read-Json $globalMcpPath
$hasGlobalEntry = $global -and $global.PSObject.Properties['mcpServers'] -and $global.mcpServers.PSObject.Properties['dsh-bridge']
if ($GlobalMcp) {
    if ($PSCmdlet.ShouldProcess($globalMcpPath, 'merge global mcp server')) {
        if ($null -eq $global) { $global = [pscustomobject]@{} }
        if (-not $global.PSObject.Properties['mcpServers']) {
            $global | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([pscustomobject]@{})
        }
        $pluginConfig = Read-Json $pluginMcpPath
        $entry = $pluginConfig.mcpServers.'dsh-bridge'
        if ($global.mcpServers.PSObject.Properties['dsh-bridge']) {
            $global.mcpServers.'dsh-bridge' = $entry
        } else {
            $global.mcpServers | Add-Member -NotePropertyName 'dsh-bridge' -NotePropertyValue $entry
        }
        Backup-File $globalMcpPath
        Write-Json $globalMcpPath $global
        Write-Step "global mcp_config merged (-GlobalMcp)"
    }
} elseif ($hasGlobalEntry) {
    if ($PSCmdlet.ShouldProcess($globalMcpPath, 'remove legacy global entry')) {
        $global.mcpServers.PSObject.Properties.Remove('dsh-bridge')
        Backup-File $globalMcpPath
        Write-Json $globalMcpPath $global
        Write-Step "removed legacy global mcp entry（改用插件级配置）"
    }
}

# --- 7. headless profile 提示 ---------------------------------------------
$profileDir = Join-Path $env:USERPROFILE ".dsh\profiles\headless"
if (-not (Test-Path -LiteralPath (Join-Path $profileDir 'package.json'))) {
    Write-Step "提醒：还没有 headless profile，先运行一次：dsh headless --help"
}

Write-Step "完成。完全退出 Antigravity 再打开，在 MCP Servers 里确认 dsh-bridge 已连接。"
Write-Step "工作区白名单：$WorkspaceRoot（在插件 mcp_config.json 的 DSH_BRIDGE_ALLOWED_ROOTS 调整）"

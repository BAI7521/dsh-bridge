<#
.SYNOPSIS
    卸载 dsh-bridge：移除插件目录（含 venv）、清掉 config.json 与全局 mcp_config.json 里的条目。

.DESCRIPTION
    只删自己写入的东西；配置文件先备份到 ~/.gemini/config/.dsh-bridge-backups/<时间戳>/。
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param()

$ErrorActionPreference = 'Stop'
$geminiDir = Join-Path $env:USERPROFILE '.gemini\config'
$pluginRoot = Join-Path $geminiDir 'plugins\dsh-bridge'
$backupRoot = Join-Path $geminiDir '.dsh-bridge-backups'
$configPath = Join-Path $geminiDir 'config.json'
$globalMcpPath = Join-Path $geminiDir 'mcp_config.json'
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

if ((Test-Path -LiteralPath $pluginRoot) -and $PSCmdlet.ShouldProcess($pluginRoot, 'remove plugin')) {
    Remove-Item -LiteralPath $pluginRoot -Recurse -Force
    Write-Step "plugin removed: $pluginRoot"
}

if ($PSCmdlet.ShouldProcess($configPath, 'disable plugin')) {
    $config = Read-Json $configPath
    if ($config -and $config.PSObject.Properties['plugins'] -and $config.plugins.PSObject.Properties['dsh-bridge']) {
        $config.plugins.PSObject.Properties.Remove('dsh-bridge')
        Backup-File $configPath
        Write-Json $configPath $config
        Write-Step "config.json cleaned"
    }
}

if ($PSCmdlet.ShouldProcess($globalMcpPath, 'remove global mcp server')) {
    $global = Read-Json $globalMcpPath
    if ($global -and $global.PSObject.Properties['mcpServers'] -and $global.mcpServers.PSObject.Properties['dsh-bridge']) {
        $global.mcpServers.PSObject.Properties.Remove('dsh-bridge')
        Backup-File $globalMcpPath
        Write-Json $globalMcpPath $global
        Write-Step "global mcp_config.json cleaned"
    }
}

Write-Step "完成。完全退出 Antigravity 再打开。"

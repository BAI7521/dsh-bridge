<#
.SYNOPSIS
    打包 dsh-bridge 发布件：dist/dsh-bridge-<version>.zip + SHA256SUMS.txt

.DESCRIPTION
    版本号取自 plugin/plugin.json。只收录运行所需文件（不含 .venv、__pycache__、dist）。
    重复执行会重建 dist 目录。

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\pack.ps1
#>
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$manifestPath = Join-Path $root 'plugin\plugin.json'
# Windows PowerShell 5.1 reads Get-Content as ANSI; force UTF-8 and drop a stray BOM.
$manifestText = [System.IO.File]::ReadAllText($manifestPath, [System.Text.Encoding]::UTF8).TrimStart([char]0xFEFF)
$manifest = $manifestText | ConvertFrom-Json
$version = $manifest.version
$dist = Join-Path $root 'dist'
$stage = Join-Path $dist "dsh-bridge-$version"
$zip = Join-Path $dist "dsh-bridge-$version.zip"

if (Test-Path -LiteralPath $dist) { Remove-Item -LiteralPath $dist -Recurse -Force }
New-Item -ItemType Directory -Force -Path (Join-Path $stage 'plugin\rules'), (Join-Path $stage 'server\dsh_bridge'), (Join-Path $stage 'tests') | Out-Null

Copy-Item -LiteralPath (Join-Path $root 'plugin\plugin.json') -Destination (Join-Path $stage 'plugin') -Force
Copy-Item -LiteralPath (Join-Path $root 'plugin\rules\AGENTS.md') -Destination (Join-Path $stage 'plugin\rules') -Force
Get-ChildItem -LiteralPath (Join-Path $root 'server\dsh_bridge') -Filter '*.py' -File |
    Copy-Item -Destination (Join-Path $stage 'server\dsh_bridge') -Force
foreach ($file in 'smoke.py', 'test_units.py', 'verify_install.py', '__init__.py') {
    Copy-Item -LiteralPath (Join-Path $root "tests\$file") -Destination (Join-Path $stage 'tests') -Force
}
foreach ($file in 'install.ps1', 'uninstall.ps1', 'pack.ps1', 'README.md') {
    Copy-Item -LiteralPath (Join-Path $root $file) -Destination $stage -Force
}

foreach ($file in 'install.ps1', 'uninstall.ps1') {
    $bytes = [System.IO.File]::ReadAllBytes((Join-Path $stage $file))
    if (-not ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)) {
        Write-Warning "$file 缺少 UTF-8 BOM；Windows PowerShell 5.1 会按 ANSI 解析中文并报语法错误"
    }
}

Compress-Archive -Path $stage -DestinationPath $zip -CompressionLevel Optimal
$hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash.ToLower()
"$hash  dsh-bridge-$version.zip" | Set-Content -LiteralPath (Join-Path $dist 'SHA256SUMS.txt') -Encoding ascii

$size = [math]::Round((Get-Item -LiteralPath $zip).Length / 1KB, 1)
Remove-Item -LiteralPath $stage -Recurse -Force
Write-Host "[pack] $zip  ($size KB)"
Write-Host "[pack] sha256 $hash"
Write-Host "[pack] 解压后运行：powershell -NoProfile -ExecutionPolicy Bypass -File .\dsh-bridge-$version\install.ps1"

# yeccsh 代码签名脚本（PowerShell 5.1 / 7 均可）
#
# 用法（在仓库根目录，二选一）：
#   # 1) 证书已导入「个人」证书存储，用指纹签名
#   pwsh build\sign.ps1 -Thumbprint <sha1指纹> -Paths dist\yeccsh\yeccsh.exe -Verify
#   # 2) 用 PFX 文件签名（PFX 只放本机/CI 临时目录，别提交进仓库）
#   pwsh build\sign.ps1 -PfxPath C:\certs\yeccsh.pfx -PfxPassword *** -Paths dist\yeccsh\yeccsh.exe -Verify
#
# 说明：
#   - -Store 默认 CurrentUser；证书装在「本地计算机\个人」时传 -Store LocalMachine（会自动加 /sm）
#   - 没传证书参数时打印「未提供签名证书，跳过」并 exit 0，方便无证书环境
#   - 任一步失败 exit 1；-Verify 时签完用 signtool verify /pa /v 复核
#   - signtool 查找顺序：$env:YECCSH_SIGNTOOL → Windows Kits\10\bin\*\x64\signtool.exe（取版本最高）
#   - 时间戳必须加：证书过期后签名仍然有效
#   - 证书申请与配置见 docs\SIGNING.md

[CmdletBinding()]
param(
    [string]$Thumbprint = "",
    [ValidateSet("CurrentUser", "LocalMachine")]
    [string]$Store = "CurrentUser",
    [string]$PfxPath = "",
    [string]$PfxPassword = "",
    [string[]]$Paths = @(),
    [switch]$Verify
)

$ErrorActionPreference = "Stop"

# 免费公共时间戳（DigiCert / RFC 3161）
$TimestampUrl = "http://timestamp.digicert.com"

function Fail {
    param([string]$Message)
    Write-Host "错误：$Message" -ForegroundColor Red
    exit 1
}

function ConvertTo-VersionOrZero {
    param([string]$Text)
    $Parsed = $null
    if ([version]::TryParse($Text, [ref]$Parsed)) {
        return $Parsed
    }
    return [version]"0.0.0.0"
}

# --- 找 signtool.exe ------------------------------------------------------
function Resolve-SignTool {
    if ($env:YECCSH_SIGNTOOL) {
        if (Test-Path $env:YECCSH_SIGNTOOL) {
            return (Resolve-Path $env:YECCSH_SIGNTOOL).Path
        }
        Fail "环境变量 YECCSH_SIGNTOOL 指向的文件不存在：$env:YECCSH_SIGNTOOL"
    }

    # 用字符串拼接而不是 Join-Path：32 位进程里 $env:ProgramFiles(x86) 可能为空，Join-Path 会直接抛异常
    $Roots = @(
        "$env:ProgramFiles\Windows Kits\10\bin",
        "${env:ProgramFiles(x86)}\Windows Kits\10\bin"
    )

    $Candidates = @()
    foreach ($Root in $Roots) {
        if (-not $Root -or -not (Test-Path $Root)) {
            continue
        }
        $Pattern = Join-Path $Root "*\x64\signtool.exe"
        if (-not (Test-Path $Pattern)) {
            continue
        }
        $Candidates += @(Get-ChildItem -Path $Pattern -File -ErrorAction SilentlyContinue)
    }

    if ($Candidates.Count -eq 0) {
        Fail ("找不到 signtool.exe。请安装 Windows SDK（勾选「Windows SDK 签名工具 / Signing Tools for Desktop Apps」）：" +
            "https://developer.microsoft.com/windows/downloads/windows-sdk/ " +
            "或设置环境变量 YECCSH_SIGNTOOL 指向 signtool.exe 的完整路径。")
    }

    $Ranked = $Candidates | ForEach-Object {
        $VersionDir = Split-Path -Leaf (Split-Path -Parent (Split-Path -Parent $_.FullName))
        [pscustomobject]@{
            Path    = $_.FullName
            Version = (ConvertTo-VersionOrZero $VersionDir)
        }
    } | Sort-Object -Property Version -Descending

    $Best = $Ranked | Select-Object -First 1
    Write-Host "==> 使用 Windows Kits $($Best.Version) 的 signtool" -ForegroundColor DarkGray
    return $Best.Path
}

# --- 归一化 -Paths（兼容逗号分隔串、多余引号、通配符）--------------------
function Expand-PathList {
    param([string[]]$Raw)
    $Result = @()
    foreach ($Item in $Raw) {
        foreach ($Piece in ("$Item" -split ',')) {
            $Trimmed = $Piece.Trim().Trim('"')
            if (-not $Trimmed) {
                continue
            }
            if ($Trimmed -match '[*?]') {
                $Matched = @(Get-ChildItem -Path $Trimmed -File -ErrorAction SilentlyContinue)
                if ($Matched.Count -eq 0) {
                    Fail "通配符没有匹配到文件：$Trimmed"
                }
                foreach ($Match in $Matched) {
                    $Result += $Match.FullName
                }
            } else {
                $Result += $Trimmed
            }
        }
    }
    return $Result
}

# --- 参数校验 -------------------------------------------------------------
if ($Thumbprint -and $PfxPath) {
    Fail "证书指纹（-Thumbprint）与 PFX（-PfxPath）只能二选一"
}

if (-not $Thumbprint -and -not $PfxPath) {
    Write-Host "==> 未提供签名证书，跳过" -ForegroundColor Yellow
    exit 0
}

$FileList = @(Expand-PathList -Raw $Paths)
if ($FileList.Count -eq 0) {
    Fail "没有要签名的文件，请用 -Paths 指定（例如 -Paths dist\yeccsh\yeccsh.exe）"
}

foreach ($File in $FileList) {
    if (-not (Test-Path -LiteralPath $File)) {
        Fail "要签名的文件不存在：$File"
    }
}

if ($PfxPath -and -not (Test-Path -LiteralPath $PfxPath)) {
    Fail "PFX 文件不存在：$PfxPath"
}

$SignTool = Resolve-SignTool
Write-Host "==> signtool：$SignTool" -ForegroundColor Cyan

# --- 签名 -----------------------------------------------------------------
$SignedCount = 0
foreach ($File in $FileList) {
    $FullPath = (Resolve-Path -LiteralPath $File).Path

    $SignArgs = @("sign")
    if ($PfxPath) {
        $SignArgs += @("/f", (Resolve-Path -LiteralPath $PfxPath).Path)
        if ($PfxPassword) {
            $SignArgs += @("/p", $PfxPassword)
        }
        Write-Host "==> 用 PFX 签名 $(Split-Path -Leaf $FullPath)" -ForegroundColor Cyan
    } else {
        if ($Store -eq "LocalMachine") {
            # 本地计算机证书存储需要 /sm
            $SignArgs += "/sm"
        }
        $SignArgs += @("/sha1", ($Thumbprint -replace '\s', '').ToUpper())
        Write-Host "==> 用证书指纹签名 $(Split-Path -Leaf $FullPath)（$Store 存储）" -ForegroundColor Cyan
    }

    $SignArgs += @("/tr", $TimestampUrl, "/td", "sha256", "/fd", "sha256", $FullPath)

    & $SignTool @SignArgs
    if ($LASTEXITCODE -ne 0) {
        Fail ("签名失败：$FullPath（退出码 $LASTEXITCODE）。" +
            "若提示找不到证书，先用 certutil -store My 或 certutil -store -user My 确认指纹；" +
            "PFX 方式则检查密码。")
    }
    $SignedCount += 1
}

# --- 校验 -----------------------------------------------------------------
if ($Verify) {
    foreach ($File in $FileList) {
        $FullPath = (Resolve-Path -LiteralPath $File).Path
        Write-Host "==> 校验签名 $(Split-Path -Leaf $FullPath)" -ForegroundColor Cyan
        & $SignTool verify /pa /v $FullPath
        if ($LASTEXITCODE -ne 0) {
            Fail "签名校验失败：$FullPath（退出码 $LASTEXITCODE）。时间戳服务不可用时可重跑签名。"
        }
    }
}

Write-Host "==> 签名完成：$SignedCount 个文件" -ForegroundColor Green
exit 0

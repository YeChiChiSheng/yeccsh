# yeccsh 发行版构建脚本（PowerShell 5.1 / 7 均可）
#
# 用法（在仓库根目录）：
#   pwsh build\build.ps1
#   pwsh build\build.ps1 -SkipTests
#   pwsh build\build.ps1 -SkipTests -SignThumbprint <sha1指纹>
#   pwsh build\build.ps1 -SkipTests -SignPfx C:\certs\yeccsh.pfx -SignPfxPassword ***
#
# 流程：读版本 → compileall → pytest → PyInstaller(onedir) → 代码签名（可选）→ 便携版 zip → SHA256SUMS
# 任一步失败立即 exit 1。构建前请先：
#   pip install -r requirements.txt -r requirements-build.txt
#
# 代码签名是可选的：不传 -SignThumbprint / -SignPfx（或对应环境变量）就跳过。
# 安装包（installer\yeccsh.iss → dist\yeccsh-setup-*.exe）由 CI 或你之后用 ISCC 生成，
# 本脚本签署 yeccsh.exe 和 yeccsh-mcp.exe，安装包编译后用 build\sign.ps1 再签一次。
# 证书申请与配置见 docs\SIGNING.md。

[CmdletBinding()]
param(
    [switch]$SkipTests,
    [string]$SignThumbprint = $env:YECCSH_SIGN_THUMBPRINT,
    [string]$SignPfx = $env:YECCSH_SIGN_PFX,
    [string]$SignPfxPassword = $env:YECCSH_SIGN_PFX_PASSWORD
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

function Fail {
    param([string]$Message)
    Write-Host "错误：$Message" -ForegroundColor Red
    exit 1
}

function Invoke-Native {
    param(
        [string]$Label,
        [string]$FilePath,
        [string[]]$Arguments
    )
    Write-Host "==> $Label" -ForegroundColor Cyan
    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        Fail "$Label 失败（退出码 $LASTEXITCODE）"
    }
}

# --- 解释器 ---------------------------------------------------------------
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (Test-Path $VenvPython) {
    $Python = $VenvPython
} else {
    $Python = "python"
}
& $Python --version
if ($LASTEXITCODE -ne 0) {
    Fail "找不到可用的 Python，请先创建 .venv 或把 python 加入 PATH"
}

# --- 版本号 ---------------------------------------------------------------
$InitFile = Join-Path $RepoRoot "yeccsh\__init__.py"
if (-not (Test-Path $InitFile)) {
    Fail "找不到 yeccsh\__init__.py"
}
$VersionMatch = Select-String -Path $InitFile -Pattern '^__version__\s*=\s*"([^"]+)"' |
    Select-Object -First 1
if (-not $VersionMatch) {
    Fail "无法从 yeccsh\__init__.py 读出 __version__"
}
$Version = $VersionMatch.Matches[0].Groups[1].Value
if ($Version -notmatch '^\d+\.\d+\.\d+') {
    Fail "版本号格式不符合预期：$Version"
}
Write-Host "==> yeccsh 版本：$Version" -ForegroundColor Cyan

# --- 语法检查 -------------------------------------------------------------
Invoke-Native "compileall" $Python @("-m", "compileall", "-q", "yeccsh", "app.py")

# --- 测试 -----------------------------------------------------------------
if ($SkipTests) {
    Write-Host "==> 跳过测试（-SkipTests）" -ForegroundColor Yellow
} else {
    Invoke-Native "pytest" $Python @("-m", "pytest", "-q")
}

# --- 图标检查（spec 里写死了 assets\yeccsh.ico）---------------------------
$Icon = Join-Path $RepoRoot "assets\yeccsh.ico"
if (-not (Test-Path $Icon)) {
    Fail "缺少图标 assets\yeccsh.ico，PyInstaller 会构建失败"
}

# --- PyInstaller ----------------------------------------------------------
Invoke-Native "PyInstaller" $Python @(
    "-m", "PyInstaller", "build\yeccsh.spec", "--noconfirm", "--clean"
)

$DistDir = Join-Path $RepoRoot "dist"
$PortableDir = Join-Path $DistDir "yeccsh"
$ExePath = Join-Path $PortableDir "yeccsh.exe"
$McpExePath = Join-Path $PortableDir "yeccsh-mcp.exe"
foreach ($Binary in @($ExePath, $McpExePath)) {
    if (-not (Test-Path -LiteralPath $Binary -PathType Leaf)) {
        Fail "PyInstaller 没有产出 $Binary"
    }
}

# 即使跳过源码测试，也必须实际启动打包后的服务端，验证 stdio 和项目权限。
Invoke-Native "验证打包后的 MCP 服务端" $Python @(
    "-B", "-X", "utf8", "scripts\check_mcp_build.py", $McpExePath
)

# --- 许可证随包分发 -------------------------------------------------------
Copy-Item (Join-Path $RepoRoot "LICENSE") $PortableDir -Force
Copy-Item (Join-Path $RepoRoot "THIRD_PARTY_NOTICES.md") $PortableDir -Force
$ThirdPartyOut = Join-Path $PortableDir "third_party"
if (Test-Path $ThirdPartyOut) {
    Remove-Item $ThirdPartyOut -Recurse -Force
}
Copy-Item (Join-Path $RepoRoot "third_party") $ThirdPartyOut -Recurse -Force

# --- 代码签名（可选，必须在打包 zip 之前）--------------------------------
$SignStatus = "未签名（没有提供签名证书）"
if ($SignThumbprint -or $SignPfx) {
    if ($SignThumbprint -and $SignPfx) {
        Fail "SignThumbprint 与 SignPfx 只能二选一"
    }
    $SignScript = Join-Path $RepoRoot "build\sign.ps1"
    if (-not (Test-Path $SignScript)) {
        Fail "找不到 build\sign.ps1"
    }

    # 用当前宿主（powershell.exe / pwsh.exe）起子进程调用，确保 sign.ps1 的 exit 1 能被拿到
    $PsExe = (Get-Process -Id $PID).Path
    if (-not $PsExe) {
        $PsExe = "powershell.exe"
    }
    $SignArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $SignScript,
        "-Paths", "$ExePath,$McpExePath", "-Verify")
    if ($SignPfx) {
        $SignArgs += @("-PfxPath", $SignPfx)
        if ($SignPfxPassword) {
            $SignArgs += @("-PfxPassword", $SignPfxPassword)
        }
        $SignStatus = "已使用证书（PFX：$(Split-Path -Leaf $SignPfx)）"
    } else {
        $SignArgs += @("-Thumbprint", $SignThumbprint)
        $SignStatus = "已使用证书（指纹：$SignThumbprint）"
    }

    Write-Host "==> 代码签名 yeccsh.exe 和 yeccsh-mcp.exe" -ForegroundColor Cyan
    & $PsExe @SignArgs
    if ($LASTEXITCODE -ne 0) {
        Fail "代码签名失败（退出码 $LASTEXITCODE），详见 docs\SIGNING.md"
    }
    if (-not (Test-Path -LiteralPath $ExePath) -or -not (Test-Path -LiteralPath $McpExePath)) {
        Fail "签名后缺少桌面端或 MCP 服务端"
    }
} else {
    Write-Host "==> 未提供签名证书，跳过代码签名（见 docs\SIGNING.md）" -ForegroundColor Yellow
}

# --- 便携版 zip -----------------------------------------------------------
$ZipPath = Join-Path $DistDir "yeccsh-portable-$Version.zip"
if (Test-Path $ZipPath) {
    Remove-Item $ZipPath -Force
}
Write-Host "==> 打包便携版 $(Split-Path $ZipPath -Leaf)" -ForegroundColor Cyan
Compress-Archive -Path (Join-Path $PortableDir "*") -DestinationPath $ZipPath -CompressionLevel Optimal
if (-not (Test-Path $ZipPath)) {
    Fail "生成便携版 zip 失败"
}

# --- SHA256 ---------------------------------------------------------------
$SumFile = Join-Path $DistDir "SHA256SUMS.txt"
$Sums = @()
$Targets = @(
    @{ Path = $ZipPath; Name = (Split-Path $ZipPath -Leaf) },
    @{ Path = $ExePath; Name = "yeccsh/yeccsh.exe" },
    @{ Path = $McpExePath; Name = "yeccsh/yeccsh-mcp.exe" }
)
foreach ($Target in $Targets) {
    $Hash = Get-FileHash -Path $Target.Path -Algorithm SHA256
    $Sums += ("{0}  {1}" -f $Hash.Hash.ToLower(), $Target.Name)
}
Set-Content -Path $SumFile -Value $Sums -Encoding ascii
Write-Host "==> 校验和已写入 dist\SHA256SUMS.txt" -ForegroundColor Cyan

Write-Host ""
Write-Host "构建完成：" -ForegroundColor Green
Write-Host "  便携版目录：dist\yeccsh\"
Write-Host "  便携版压缩包：$(Split-Path $ZipPath -Leaf)"
Write-Host "  校验和：dist\SHA256SUMS.txt"
Write-Host "  签名：$SignStatus"
if (-not $SignStatus.StartsWith("已使用证书")) {
    Write-Host "  提示：安装包编译后可用 pwsh build\sign.ps1 -Paths dist\yeccsh-setup-*.exe 补签，详见 docs\SIGNING.md"
}

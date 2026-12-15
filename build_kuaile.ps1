param([string]$PythonPath = "", [switch]$Clean)

# 快乐跑步打包脚本（Windows PowerShell）。
# 不打包 React 前端，不需要 Node.js / npm；只用 PyInstaller + Inno Setup 6。
# 用法：.\build_kuaile.ps1
#   （默认用 .\venv\Scripts\python.exe；也可用 -PythonPath 指定 Python。）
# 产物：dist\v<版本>\KuailePaobu\（可直接运行 快乐跑步.exe）
#       dist\v<版本>\installer\快乐跑步-Setup.exe（装完桌面有快捷方式）

$ErrorActionPreference = "Stop"
$previousNoUserSite = $env:PYTHONNOUSERSITE
$previousTemp = $env:TEMP
$previousTmp = $env:TMP
$env:PYTHONNOUSERSITE = "1"
try {
    Set-Location $PSScriptRoot
    $python = if ($PythonPath) { $PythonPath } else { Join-Path $PSScriptRoot "venv\Scripts\python.exe" }

    if (-not (Test-Path $python)) {
        throw "Python was not found: $python. Prepare the project environment first."
    }

    $appVersion = & $python -c "from app_info import APP_VERSION; print(APP_VERSION)"
    if ($LASTEXITCODE -ne 0 -or $appVersion -notmatch '^\d+\.\d+\.\d+$') {
        throw "Cannot read the application version."
    }
    $distDir = Join-Path $PSScriptRoot "dist\v$appVersion"
    $workDir = Join-Path $PSScriptRoot "build\v$appVersion"
    $bundleDir = Join-Path $distDir "KuailePaobu"
    $installerDir = Join-Path $distDir "installer"

    $cleanArguments = if ($Clean) { @("--clean") } else { @() }
    & $python -m PyInstaller @cleanArguments --noconfirm --distpath $distDir --workpath $workDir kuaile.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed (exit $LASTEXITCODE)." }

    $iscc = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    $isccPath = if ($iscc) { $iscc.Source } else { $null }
    if (-not $isccPath) {
        $candidates = @(
            "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
            "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
            "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
        )
        $isccPath = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    }

    if ($isccPath) {
        & $isccPath "/DMyBuildDir=$bundleDir" "/DMyInstallerDir=$installerDir" installer.iss
        if ($LASTEXITCODE -ne 0) { throw "Installer build failed." }
        $installerPath = Join-Path $installerDir "快乐跑步-Setup.exe"
        $hash = (Get-FileHash -LiteralPath $installerPath -Algorithm SHA256).Hash.ToLowerInvariant()
        "$hash  快乐跑步-Setup.exe" | Set-Content -LiteralPath (Join-Path $installerDir "SHA256SUMS.txt") -Encoding ascii
        Write-Host "Installer created: $installerPath" -ForegroundColor Green
    }
    else {
        Write-Host "Bundle created: $bundleDir. Install Inno Setup 6 to build the installer." -ForegroundColor Yellow
    }

}
finally {
    $env:TEMP = $previousTemp
    $env:TMP = $previousTmp
    if ($null -eq $previousNoUserSite) {
        Remove-Item Env:PYTHONNOUSERSITE -ErrorAction SilentlyContinue
    }
    else {
        $env:PYTHONNOUSERSITE = $previousNoUserSite
    }
}

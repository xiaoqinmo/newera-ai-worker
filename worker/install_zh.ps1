# 安装中文字体并把系统区域设为 zh-CN。Windows 工具机启动时执行。
$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$srcDir = Join-Path $root 'assets\fonts'
$dstDir = 'C:\Windows\Fonts'
$regPath = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts'
$binDir = 'C:\workspace\bin\fonts'
New-Item -ItemType Directory -Force -Path $binDir | Out-Null

$fonts = @()
if (Test-Path $srcDir) { $fonts += @(Get-ChildItem $srcDir -File | Where-Object { $_.Extension -in '.otf','.ttf','.ttc' }) }
# 仓库里没有字体时回退到 bin 目录（允许运维手工放置）
if ($fonts.Count -eq 0 -and (Test-Path $binDir)) { $fonts += @(Get-ChildItem $binDir -File | Where-Object { $_.Extension -in '.otf','.ttf','.ttc' }) }

$installed = 0
foreach ($f in $fonts) {
    $target = Join-Path $dstDir $f.Name
    if (-not (Test-Path $target)) {
        Copy-Item $f.FullName $target -Force
    }
    $family = [System.IO.Path]::GetFileNameWithoutExtension($f.Name)
    New-ItemProperty -Path $regPath -Name ("$family (TrueType)") -Value $f.Name -PropertyType String -Force | Out-Null
    Copy-Item $f.FullName (Join-Path $binDir $f.Name) -Force
    $installed++
}
if ($installed -gt 0) { Write-Host "installed fonts: $installed" }

# 广播字体变更，让已运行的程序也能识别新字体
Add-Type -Namespace Win32 -Name FontNotify -MemberDefinition @'
[DllImport("user32.dll")] public static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint Msg, IntPtr wParam, IntPtr lParam, uint fuFlags, uint uTimeout, out IntPtr lpdwResult);
'@
$res = [IntPtr]::Zero
[Win32.FontNotify]::SendMessageTimeout([IntPtr]0xffff, 0x001D, [IntPtr]::Zero, [IntPtr]::Zero, 2, 1000, [ref]$res) | Out-Null

# 区域与语言：中文显示、排序、输入法默认中文
try { Set-WinSystemLocale -SystemLocale zh-CN } catch {}
try { Set-Culture zh-CN } catch {}
try { Set-WinUILanguageOverride -Language zh-CN } catch {}
try { Set-WinUserLanguageList -LanguageList zh-CN -Force } catch {}

# 让 .NET WinForms 默认字体回退到中文可用字体
$fontLink = 'HKCU:\Control Panel\Desktop'
New-ItemProperty -Path $fontLink -Name 'FontSubstitutes' -PropertyType String -Value '' -Force -ErrorAction SilentlyContinue | Out-Null

Write-Host "zh-CN locale ready; fonts dir: $dstDir"

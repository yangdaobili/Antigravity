@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\agy\bin\agy.exe" goto ready
for %%I in (agy.exe) do if not "%%~$PATH:I"=="" goto ready

echo 正在运行 Google Antigravity CLI 官方安装脚本，需要联网。
powershell.exe -NoProfile -Command "$ErrorActionPreference = 'Stop'; Invoke-RestMethod 'https://antigravity.google/cli/install.ps1' | Invoke-Expression"
if errorlevel 1 goto failed
if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\agy\bin\agy.exe" goto ready
powershell.exe -NoProfile -Command "$env:Path += ';' + [Environment]::GetEnvironmentVariable('Path','User'); if (-not (Get-Command agy.exe -CommandType Application -ErrorAction SilentlyContinue)) { exit 1 }"
if errorlevel 1 goto failed

:ready
echo 已找到 agy。请打开 Antigravity 桌面端并确认已登录。
echo 如果 CLI 首次启动要求设置或登录，请在新终端运行 agy 并按提示完成。
echo 现在可以双击运行提示词胶囊。
pause
exit /b 0

:failed
echo 未找到可用的 agy，请查看上方安装提示，或按官方文档手动安装。
echo https://antigravity.google/docs/getting-started?tab=cli
pause
exit /b 1

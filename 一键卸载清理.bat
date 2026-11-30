@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
set "CAPSULE_EXE=%~dp0提示词胶囊.exe"
set "CAPSULE_SETUP=$ErrorActionPreference = 'Stop'; if (-not $env:LOCALAPPDATA -or -not $env:TEMP -or -not $env:APPDATA) { throw 'LOCALAPPDATA, TEMP or APPDATA is missing.' };"
set "CAPSULE_FIND=$session = (Get-Process -Id $PID).SessionId; $processes = @(Get-CimInstance Win32_Process -Filter ('SessionId = {0}' -f $session)); $apps = @($processes | Where-Object { $_.ExecutablePath -eq $env:CAPSULE_EXE -or ($_.Name -in 'pythonw.exe','python.exe' -and $_.CommandLine -match '(?:^|\s)-m\s+\x22?prompt_capsule\.app\x22?(?:\s|$)') });"
set "CAPSULE_STOP=$children = @($processes | Where-Object { $_.Name -eq 'agy.exe' -and $_.ParentProcessId -in $apps.ProcessId }); foreach ($entry in $children + @($apps | Sort-Object CreationDate -Descending)) { $process = Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue; if ($process -and $process.Path -and $process.Path -eq $entry.ExecutablePath -and [Math]::Abs(($process.StartTime - $entry.CreationDate).TotalMilliseconds) -le 1) { $process.Kill(); $process.WaitForExit() } };"
set "CAPSULE_TARGETS=@(@{Root=$env:LOCALAPPDATA; Leaf='PromptCapsule'}, @{Root=$env:TEMP; Leaf='prompt_capsule_isolated_ws'})"
set "CAPSULE_REMOVE=foreach ($target in (%CAPSULE_TARGETS%)) { $base = (Resolve-Path -LiteralPath $target.Root).ProviderPath; $path = Join-Path $base $target.Leaf; if (Test-Path -LiteralPath $path) { $item = Get-Item -LiteralPath $path -Force; if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Parent.FullName.TrimEnd('\') -ne $base.TrimEnd('\')) { throw ('Unexpected cleanup path: ' + $path) }; [IO.Directory]::Delete($item.FullName, $true) } }"
set "CAPSULE_STARTUP=; $entry = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\AntigravityPromptCapsule.cmd'; try { [IO.File]::Delete($entry) } catch [IO.DirectoryNotFoundException] {}"
powershell.exe -NoProfile -Command "& ([scriptblock]::Create($env:CAPSULE_SETUP + $env:CAPSULE_FIND + $env:CAPSULE_STOP + $env:CAPSULE_REMOVE + $env:CAPSULE_STARTUP))"
if errorlevel 1 (
    echo 清理失败，请查看上方提示后重试。
    pause
    exit /b 1
)
echo 清理成功，已删除提示词胶囊的本地数据、临时文件和开机自启项。
pause
exit /b 0

@echo off
chcp 65001 >nul
title Y2A-Auto - YouTube to AcFun
setlocal
echo.
echo ================================================
echo    Y2A-Auto - YouTube to AcFun
echo ================================================
rem Clear injected env vars to protect yt-dlp child processes
set "NODE_OPTIONS="
set "PYTHONSTARTUP="
set "PYTHONPATH="
rem Deno: required JS runtime for yt-dlp YouTube n-challenge solver
set "PATH=C:\Users\chenkui\tools\deno;%PATH%"
set PORT=5300
cd /d "D:\Program Files\Y2A-Auto"

rem ---- 单实例保护：端口 5300 已有监听时不再直接拉起第二个实例 ----
rem （重复启动会与运行中的实例冲突，旧实例被杀时可能留下孤儿任务）
set "RUNNING_PID="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr /C:":5300 " ^| findstr /I "LISTENING"') do set "RUNNING_PID=%%a"

if "%RUNNING_PID%"=="" goto :launch

echo.
echo [提示] 服务已在运行中（PID %RUNNING_PID%，http://localhost:5300）。
echo 再次启动会与运行中的实例冲突。
echo.
choice /C RQ /N /M "  [R] 优雅重启（等当前任务结束后自动重启）  [Q] 退出："
if errorlevel 2 goto :end
echo.
echo 开始优雅重启（暂停调度 -^> 等待任务结束 -^> 重启 -^> 恢复调度）...
"C:\Program Files\Python\Python312\python.exe" scripts\graceful_restart.py
echo.
echo 重启完成，服务已在后台运行：http://localhost:5300
goto :end

:launch
echo Starting... port 5300
echo Web UI: http://localhost:5300
echo.
echo Stop: press Ctrl+C
echo ================================================
echo.
rem Port 5300: 5000 used by DB_Sync; 5500 falls in Hyper-V reserved range
"C:\Program Files\Python\Python312\python.exe" -u app.py
if not "%errorlevel%"=="0" echo Program exited with error code: %errorlevel%
echo.
echo Program exited. Press any key to close...
pause >nul

:end
endlocal

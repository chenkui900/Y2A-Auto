@echo off
chcp 65001 >nul
title Y2A-Auto - 优雅重启
setlocal
rem Clear injected env vars to protect yt-dlp child processes
set "NODE_OPTIONS="
set "PYTHONSTARTUP="
set "PYTHONPATH="
set "PATH=C:\Users\chenkui\tools\deno;%PATH%"
set PORT=5300
cd /d "D:\Program Files\Y2A-Auto"

echo.
echo ================================================
echo    Y2A-Auto 优雅重启
echo ================================================
echo 流程：暂停下载/上传调度 -^> 等待当前任务结束 -^> 重启 -^> 恢复调度
echo （服务未运行时会直接冷启动）
echo.
"C:\Program Files\Python\Python312\python.exe" scripts\graceful_restart.py
echo.
echo 完成。服务地址：http://localhost:5300
pause
endlocal

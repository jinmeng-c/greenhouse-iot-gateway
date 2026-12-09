@echo off
chcp 65001 >nul
title 温室网关
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [错误] 还没有创建 .venv。
  echo        请先双击「安装依赖.bat」，或按《操作手册》第 3 章手动安装。
  echo.
  pause
  exit /b 1
)

echo ============================================
echo   温室网关启动中...
echo   本机网页 : http://127.0.0.1:8000
echo   模拟器   : http://10.0.2.2:8000
echo   真机     : http://电脑局域网IP:8000
echo.
echo   关闭本窗口 = 停止网关。
echo   不要同时开第二个网关实例。
echo ============================================
echo.

".venv\Scripts\python.exe" app.py --host 0.0.0.0

echo.
echo 网关已退出。按任意键关闭窗口。
pause >nul

@echo off
chcp 65001 >nul
title 安装网关依赖
cd /d "%~dp0"

echo ============================================
echo   温室网关 - 依赖安装（Python 3.11）
echo   会创建 .venv 并安装 flask / torch / 人脸 / 车牌 等依赖
echo   约 1~2 GB，请保持联网，耐心等待
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没有找到 Python。
  echo        请先安装 Python 3.11 64 位，安装时勾选 "Add python.exe to PATH"。
  echo.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo 正在创建虚拟环境 .venv ...
  python -m venv .venv
  if errorlevel 1 (
    echo [错误] 创建虚拟环境失败。
    pause
    exit /b 1
  )
)

echo 正在升级 pip ...
".venv\Scripts\python.exe" -m pip install --upgrade pip

echo.
echo 正在安装依赖（清华镜像）...
".venv\Scripts\python.exe" -m pip install -r "requirements_full.txt" -i https://pypi.tuna.tsinghua.edu.cn/simple
if errorlevel 1 (
  echo.
  echo [错误] 依赖安装失败。请把上面的报错发给维护人；
  echo        或按《操作手册》第 3 章手动安装。
  pause
  exit /b 1
)

echo.
echo --------------------------------------------
echo 验证安装结果：
".venv\Scripts\python.exe" -c "import flask, serial, yaml, paho.mqtt.client; print('  gateway base OK')"
".venv\Scripts\python.exe" -c "import torch, torchvision, facenet_pytorch, cv2; print('  face OK')"
".venv\Scripts\python.exe" -c "import hyperlpr3, onnxruntime; print('  plate OK')"
echo --------------------------------------------
echo.
echo 完成。双击「启动网关.bat」即可启动。
pause >nul

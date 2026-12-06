@echo off
chcp 65001 >nul
title 数字衣橱 x PixPin 本地桥
cd /d "%~dp0"
set "PYEXE="
where python >nul 2>nul
if not errorlevel 1 set "PYEXE=python"
if not defined PYEXE (
  where py >nul 2>nul
  if not errorlevel 1 set "PYEXE=py"
)
if not defined PYEXE (
  if exist "C:\Program Files\Tencent\Marvis\MarvisAgent\1.60.3700.862\runtime\python311\python.exe" set "PYEXE=C:\Program Files\Tencent\Marvis\MarvisAgent\1.60.3700.862\runtime\python311\python.exe"
)
if not defined PYEXE (
  echo 未找到 Python，请安装 Python 3 或修改本文件中的 PYEXE 路径。
  pause
  exit /b 1
)
echo 正在启动本地桥，浏览器会自动打开 http://127.0.0.1:17650/
"%PYEXE%" "%~dp0pixpin_bridge.py"
echo.
echo 本地桥已退出。
pause

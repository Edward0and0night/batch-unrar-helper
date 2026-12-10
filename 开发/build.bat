@echo off
rem ============================================================
rem  批量解压助手 —— 一键打包（双击本文件即可）
rem
rem  实际工作由 开发\打包.py 完成：中文路径在批处理里会因代码页
rem  不同而乱码，Python 全程走 Unicode API，不会有这个问题。
rem
rem  前置条件：已安装 Python 3.10+（PyInstaller 缺失时会自动安装）
rem  产物：<项目根>\批量解压助手.exe（含内嵌 7-Zip，可直接发给别人）
rem ============================================================
setlocal
cd /d "%~dp0"

python -c "import sys" >nul 2>&1
if errorlevel 1 (
    echo [失败] 没有找到 Python，请先安装 Python 3.10 或更高版本。
    echo        下载地址：https://www.python.org/downloads/
    pause
    exit /b 1
)

python "%~dp0打包.py"
set RC=%ERRORLEVEL%
echo.
if not "%RC%"=="0" echo 打包未成功，退出码 %RC%
pause
exit /b %RC%

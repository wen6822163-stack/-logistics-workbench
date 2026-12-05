@echo off
chcp 65001 >nul
REM 后勤工作台 · 团队同步服务启动脚本（Windows）
REM 双击本文件即可启动。可选参数：start.bat --port 8787 --token 你的口令
REM 注意：仅供局域网试用，不要做端口映射或暴露到公网。
REM 本窗口请保持打开，关闭窗口即停止服务。
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel%==0 (
  py -3 server.py %*
  goto :end
)
where python >nul 2>&1
if %errorlevel%==0 (
  python server.py %*
  goto :end
)
echo 未找到 Python 3。请先安装 Python 3（安装时勾选 Add Python to PATH），然后再双击本脚本。
pause
exit /b 1
:end
if errorlevel 1 pause

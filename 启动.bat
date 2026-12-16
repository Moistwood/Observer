@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [错误] 未找到虚拟环境 .venv
  echo 请先在项目目录执行：
  echo   py -3.12 -m venv .venv
  echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
  pause
  exit /b 1
)

if not exist ".env" (
  copy /y "env.example" ".env" >nul
  echo 已从 env.example 生成 .env
  echo 默认管理员：admin / please-change-me（登录后请到「设置」页修改密码，并修改 .env 里的 SECRET_KEY）
  echo.
)

echo 启动后请在浏览器打开：http://127.0.0.1:8001 （端口可在 .env 的 PORT 修改）
".venv\Scripts\python.exe" run.py
if errorlevel 1 pause

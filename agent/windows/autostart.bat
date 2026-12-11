@echo off
chcp 65001 >nul
rem Запускается Планировщиком каждый час: обновляет программу, забирает проверки у бота, открывает браузер,
rem отправляет результат.
cd /d "%~dp0"
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing https://raw.githubusercontent.com/Esp47291/taskbot/main/agent/review_agent.py -OutFile review_agent.new -TimeoutSec 30; if ((Get-Item review_agent.new).Length -gt 5000) { Move-Item -Force review_agent.new review_agent.py } } catch { }" >nul 2>nul
start "ReviewAgent" /min cmd /c "py review_agent.py once"

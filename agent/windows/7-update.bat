@echo off
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -Command "Invoke-WebRequest -UseBasicParsing https://raw.githubusercontent.com/Esp47291/taskbot/main/agent/review_agent.py -OutFile review_agent.py"
echo  Программа обновлена.
pause

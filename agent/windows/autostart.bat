@echo off
chcp 65001 >nul
rem Запускается Планировщиком каждый час: забирает проверки у бота, открывает браузер, отправляет результат.
cd /d "%~dp0"
start "ReviewAgent" /min cmd /c "py review_agent.py once"

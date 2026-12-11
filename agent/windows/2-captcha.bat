@echo off
chcp 65001 >nul
title Проверка отзывов — капча и вход
cd /d "%~dp0"
echo  Откроется браузер агента. Пройди капчу, если она есть, и закрой окно.
py review_agent.py login
pause

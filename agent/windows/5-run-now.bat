@echo off
chcp 65001 >nul
title Проверка отзывов — запуск сейчас
cd /d "%~dp0"
py review_agent.py once
pause

@echo off
chcp 65001 >nul
title Проверка отзывов — одна ссылка
cd /d "%~dp0"
set /p URL= Вставь ссылку на отзыв (кнопка "Поделиться" под отзывом) и нажми Enter: 
py review_agent.py test "%URL%"
if exist test_shot.jpg start "" test_shot.jpg
pause

@echo off
chcp 65001 >nul
title Проверка отзывов — одна ссылка
cd /d "%~dp0"
echo.
echo  Вариант 1: ссылка на САМ отзыв (кнопка "Поделиться" под отзывом) — текст не вводи, просто Enter.
echo  Вариант 2: ссылка на ЗАВЕДЕНИЕ + текст отзыва — агент пролистает последние 100 отзывов и поищет текст.
echo.
set /p URL= Ссылка: 
set "TEXT="
set /p TEXT= Текст отзыва (можно начало, 5-10 слов; Enter — пропустить): 
if defined TEXT ( py review_agent.py test "%URL%" "%TEXT%" ) else ( py review_agent.py test "%URL%" )
if exist test_shot.jpg start "" test_shot.jpg
pause

@echo off
chcp 65001 >nul
title Проверка отзывов — установка
cd /d "%~dp0"
echo.
echo  ==== Проверка отзывов: установка ====
echo.
where py >nul 2>nul
if errorlevel 1 (
  echo  Не найден Python. Поставь его с https://www.python.org/downloads/
  echo  При установке ОБЯЗАТЕЛЬНО отметь галочку "Add Python to PATH", потом запусти этот файл снова.
  start https://www.python.org/downloads/
  pause
  exit /b 1
)
echo  [1/5] Ставлю Playwright (управление браузером)...
py -m pip install --upgrade --quiet playwright
if errorlevel 1 ( echo  Не получилось поставить Playwright. & pause & exit /b 1 )
echo  [2/5] Ставлю запасной браузер (если нет Chrome)...
py -m playwright install chromium
echo.
echo  [3/5] Подключение к боту.
echo  Токен — в админке бота: Проверка - "На месте?" - "Бот перепроверяет отзывы" - "Как подключить агента" (строка setup, длинный код).
if exist review_agent.json (
  echo  Уже подключено. Чтобы сменить токен — удали файл review_agent.json и запусти установку снова.
) else (
  set /p TOKEN= Вставь токен и нажми Enter: 
  call py review_agent.py setup https://45-138-27-159.nip.io %%TOKEN%% home
)
echo.
echo  [4/5] Сейчас откроется браузер с Яндекс Картами.
echo  Если увидишь капчу "Я не робот" — пройди её. Можно войти в свой Яндекс-аккаунт (так капчи будет меньше).
echo  Когда карта нормально откроется — закрой окно браузера.
pause
py review_agent.py login
echo.
echo  [5/5] Включаю автозапуск каждый час (пока ты вошёл в Windows)...
schtasks /Create /TN "ReviewAgent" /SC HOURLY /TR "\"%~dp0autostart.bat\"" /IT /F >nul
if errorlevel 1 ( echo  Не получилось создать задачу в Планировщике. Запусти этот файл правой кнопкой - "Запуск от имени администратора". ) else ( echo  Готово: проверка будет запускаться каждый час. )
echo.
echo  Проверить одну ссылку вручную — файл 3-test-link.bat
echo  Журнал — 4-log.bat
echo.
pause

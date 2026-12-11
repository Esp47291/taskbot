@echo off
chcp 65001 >nul
title Проверка отзывов — журнал
cd /d "%~dp0"
if exist agent.log ( powershell -NoProfile -Command "Get-Content -Encoding UTF8 -Tail 40 agent.log" ) else ( echo  Журнала пока нет — агент ещё не запускался. )
echo.
schtasks /Query /TN "ReviewAgent" 2>nul || echo  Автозапуск не включён — запусти 1-install.bat
pause

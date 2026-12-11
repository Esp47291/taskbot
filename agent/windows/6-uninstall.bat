@echo off
chcp 65001 >nul
schtasks /Delete /TN "ReviewAgent" /F
echo  Автозапуск убран. Папку можно удалить.
pause

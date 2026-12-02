@echo off
cd /d "C:\Users\Administrator.DESKTOP-78D2CT4\Documents\deepseek-harness\default-workspace\unified_gateway"
:loop
"C:\Python311\python.exe" unified_gateway.py >> gateway.log 2>&1
echo [%date% %time%] python exited code=%errorlevel% >> gateway.log
ping -n 31 127.0.0.1 >nul
goto loop

@echo off
title TrafficMonitor IoT - Web Surveillance System
cd /d "%~dp0"
echo ========================================================
echo  KHOI DONG HE THONG GIAM SAT GIAO THONG TRAFFIC MONITOR IoT
echo ========================================================
powershell -NoProfile -Command "$root = (Get-Location).Path.TrimEnd('\'); $old = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*manage.py*runserver*' -and ($_.CommandLine -like ('*' + $root + '*') -or $_.ExecutablePath -like ($root + '*') -or $_.CommandLine -like '*127.0.0.1:8000*') }); if ($old.Count -gt 0) { Write-Host ('[Don dep] Dang dung ' + $old.Count + ' tien trinh runserver cu...'); $old | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Start-Sleep -Milliseconds 600 }"
echo Web Server dang khoi dong tai dia chi:
echo    http://127.0.0.1:8000/
echo.
echo Hay mo trinh duyet va truy cap http://127.0.0.1:8000/
echo Nhan Ctrl+C tren cua so nay neu muon dung server.
echo ========================================================
echo.

".venv\Scripts\python.exe" manage.py runserver 127.0.0.1:8000 --noreload
pause

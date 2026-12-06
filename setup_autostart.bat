@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "TARGET=%~dp0start.bat"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\AI-Producer-Bot.lnk'); $s.TargetPath='%TARGET%'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7; $s.Save()"
if errorlevel 1 (
  echo Failed. Take a screenshot and send it to Claude.
) else (
  echo Done. The bot will start automatically (minimized) every time you log in to Windows.
)
pause

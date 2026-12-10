@echo off
title Lead_Outreach_Automatizer (Port 8050)
cd /d "%~dp0"
echo Lead_Outreach_Automatizer baslatiliyor: http://127.0.0.1:8050
python -m uvicorn outreach_app.app:app --host 127.0.0.1 --port 8050
pause

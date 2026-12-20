@echo off
cd /d "%~dp0"
py -m pip install -q -r requirements.txt
py tide_terminal.py %*
pause

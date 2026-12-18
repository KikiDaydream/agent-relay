@echo off
python "%~dp0run_relay.py" %*
exit /b %errorlevel%

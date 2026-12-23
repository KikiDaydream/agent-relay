@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Search only PATH. Keep the caller's directory and the search policy of
rem commands launched by "record" unchanged.
setlocal
if not defined PATHEXT set "PATHEXT=.COM;.EXE;.BAT;.CMD"
set "exts=%PATHEXT:"=%"
set quote=^"

:next
setlocal EnableDelayedExpansion
:skipEmpty
if not defined PATH goto missing
if "!PATH:~0,1!"==";" (
    set "PATH=!PATH:~1!"
    goto skipEmpty
)
rem Split at the closing quote for a quoted directory (it may contain a
rem semicolon). Disable expansion again before using names containing !.
set "sep=;"
if "!PATH:~0,1!"=="!quote!" set sep=^"
for /f tokens^=1*^ delims^=^%sep% %%D in ("!PATH!") do (
    endlocal
    for %%X in ("%exts:;=";"%") do if exist "%%D\python%%~X" if not exist "%%D\python%%~X\" (
        set "python=%%D\python%%~X"
        goto run
    )
    set "PATH=%%E"
    goto next
)

:missing
>&2 echo relay: python not found on PATH.
exit /b 9009

:run
rem Restore the environment and leave Python last so ERRORLEVEL cannot mask its status.
endlocal & "%python%" "%~dp0run_relay.py" %*

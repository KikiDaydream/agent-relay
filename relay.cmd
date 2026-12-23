@echo off
setlocal EnableExtensions DisableDelayedExpansion
setlocal EnableDelayedExpansion
rem Search PATH in order, including the current directory only if listed.
rem Within each directory follow PATHEXT order, skipping quoted extensions.
if not defined PATHEXT set "PATHEXT=.COM;.EXE;.BAT;.CMD"
set "exts="
:extensions
for /f "tokens=1* delims=;" %%X in ("!PATHEXT!") do (
    set "ext=%%X"
    set "unquoted=!ext:"=!"
    if "!ext!"=="!unquoted!" set exts=!exts! "!ext!"
    set "PATHEXT=%%Y"
    goto extensions
)

rem Quotes can surround just part of a directory. Only a semicolon outside
rem quotes ends it. Keep the lookup local so "record" inherits the original PATH.
set "dirs=!PATH!;"
set "dir="
set "quoted="
set quote=^"
rem Scan up to the cmd.exe environment variable length limit.
for /l %%I in (0,1,8191) do (
    set "ch=!dirs:~%%I,1!"
    if not defined ch goto missing
    if "!ch!"=="!quote!" (
        if defined quoted (set "quoted=") else set "quoted=1"
    )
    if "!ch!!quoted!"==";" (
        if defined dir (
            set "dir=!dir:"=!"
            if not defined dir goto missing
            for %%X in (!exts!) do (
                set "python=!dir!\python%%~X"
                if exist "!python!" if not exist "!python!\" goto run
            )
            set "dir="
        )
    ) else set "dir=!dir!!ch!"
)

:missing
>&2 echo relay: python not found on PATH.
exit /b 9009

:run
rem Restore the environment and leave Python last so ERRORLEVEL cannot mask its status.
endlocal & "%python%" "%~dp0run_relay.py" %*

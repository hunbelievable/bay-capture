@echo off
REM The session launcher moved to the bay-ops repo (2026-11-18). This forwards to it, so the
REM desktop shortcut and anything else that calls ops\start_managed.bat keeps working.
REM   start_managed.bat              the play profile
REM   start_managed.bat recording    another profile
call "%~dp0..\..\bay-ops\start_managed.bat" %*
exit /b %errorlevel%

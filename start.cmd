@echo off
rem Starts Agent Monitor without a console window. Arguments are passed on (e.g. --screen --monitor 2).
start "" pyw -3.12 "%~dp0agent-monitor.pyw" %*

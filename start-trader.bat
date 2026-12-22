@echo off
rem Headless start (no console window) — used by the logon scheduled task.
cd /d %~dp0
start "" "C:\Users\saint\AppData\Local\Python\pythoncore-3.15-64\pythonw.exe" trader.py --paper

@echo off
rem Double-click to connect this computer to the CATIA farm.
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/VladimirGarmanov/catia-AI/farm/join.ps1 | iex"
pause

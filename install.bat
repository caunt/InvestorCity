@echo off
rem InvestorCity: first-boot setup of a fresh Windows. dockur copies this folder to C:\OEM and runs this file once,
rem at the end of the install. The steps are in setup.ps1; its log is C:\OEM\setup.log.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"

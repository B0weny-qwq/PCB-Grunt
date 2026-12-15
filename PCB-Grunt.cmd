@echo off
cd /d "%~dp0"
python -B scripts\pcb_workflow.py cli fab ui --port 0
if errorlevel 1 pause

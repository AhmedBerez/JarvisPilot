@echo off
rem Start the always-on Jarvis wake listener in the background (no console).
start "" "__PYTHONW__" "__WAKE_DIR__\jarvis_wake.py"

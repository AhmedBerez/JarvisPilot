@echo off
rem Stop the wake listener, any warm speech worker, and the Phase 4 LLM router.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.Name -like 'python*') -and (($_.CommandLine -like '*jarvis_wake.py*') -or ($_.CommandLine -like '*jarvis_turn.py*') -or ($_.CommandLine -like '*llm_router.py*') -or ($_.CommandLine -like '*discord_rpc_service.py*')) } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"

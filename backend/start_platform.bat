@echo off
chcp 65001 >nul
cd /d "%~dp0"
"D:\rgzn\1\envs\torch_gpu\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8080 >> D:\ollama\uvicorn.log 2>&1

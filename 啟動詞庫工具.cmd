@echo off
rem Rime 詞庫工具：用 PIME 內附的 Python 在背景開本機網頁（沒人用兩分鐘會自己結束）
set "PYW=%ProgramFiles(x86)%\PIME\python\python3\pythonw.exe"
if not exist "%PYW%" set "PYW=%ProgramFiles%\PIME\python\python3\pythonw.exe"
if not exist "%PYW%" (
  chcp 65001 >nul
  echo 找不到 PIME 內附的 Python，請確認 PIME 已安裝。
  pause
  exit /b 1
)
start "" "%PYW%" "%~dp0app.py"

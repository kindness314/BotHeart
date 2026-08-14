@echo off
rem ============================================================
rem BotHeart 一键部署启动（Windows 双击入口）
rem ============================================================
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1"

@echo off
rem ============================================================
rem BotHeart 一键卸载（Windows 双击入口）
rem 警告：会删除数据卷与本地数据，不可恢复！
rem ============================================================
chcp 65001 >nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1"

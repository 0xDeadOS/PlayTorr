@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "dist\PlayTorr\PlayTorr.exe" (
    start "" "dist\PlayTorr\PlayTorr.exe" %*
) else if exist "dist\TorrentVideoP\TorrentVideoP.exe" (
    start "" "dist\TorrentVideoP\TorrentVideoP.exe" %*
) else (
    python desktop_app.py %*
)

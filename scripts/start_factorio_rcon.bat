@echo off
chcp 65001 >nul
rem 启动带 RCON 的异星工厂专用服务器（联机：玩家用游戏里的“多人游戏 → 直接连接”连 本机IP:34197）。
rem 用法：start_factorio_rcon.bat 存档.zip [RCON端口] [游戏端口]
rem 可用环境变量覆盖：FACTORIO_DIR、FAI_RCON_PASSWORD_FILE（默认 server\rcon.pw）
setlocal EnableExtensions

if "%~1"=="" (
  echo 用法: %~nx0 存档.zip [RCON端口=27015] [游戏端口=34197]
  exit /b 2
)
set "SAVE=%~f1"
set "RCON_PORT=%~2"
if "%RCON_PORT%"=="" set "RCON_PORT=27015"
set "GAME_PORT=%~3"
if "%GAME_PORT%"=="" set "GAME_PORT=34197"
if "%FACTORIO_DIR%"=="" (
  if exist "C:\Program Files (x86)\Steam\steamapps\common\Factorio\bin\x64\factorio.exe" (
    set "FACTORIO_DIR=C:\Program Files (x86)\Steam\steamapps\common\Factorio"
  ) else if exist "C:\Program Files\Factorio\bin\x64\factorio.exe" (
    set "FACTORIO_DIR=C:\Program Files\Factorio"
  ) else (
    set "FACTORIO_DIR=D:\game\factorio"
  )
)
set "ROOT=%~dp0.."
if "%FAI_RCON_PASSWORD_FILE%"=="" set "FAI_RCON_PASSWORD_FILE=%ROOT%\server\rcon.pw"
set "EXE=%FACTORIO_DIR%\bin\x64\factorio.exe"

if not exist "%EXE%" (
  echo 找不到 %EXE%，请设置 FACTORIO_DIR
  exit /b 1
)
if not exist "%SAVE%" (
  echo 找不到存档 %SAVE%
  exit /b 1
)

rem 没有密码文件就生成一个 32 位随机密码（通过环境变量传路径，避免单引号/特殊字符注入，并自动建父目录）
if not exist "%FAI_RCON_PASSWORD_FILE%" (
  powershell -NoProfile -Command "$p=$env:FAI_RCON_PASSWORD_FILE;$d=[IO.Path]::GetDirectoryName($p);if($d){[IO.Directory]::CreateDirectory($d)|Out-Null};$b=New-Object byte[] 24;[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b);[IO.File]::WriteAllText($p,[Convert]::ToBase64String($b).Replace('/','x').Replace('+','y'))"
  if errorlevel 1 (
    echo 生成 RCON 密码文件失败: %FAI_RCON_PASSWORD_FILE%
    exit /b 1
  )
  echo 已生成 RCON 密码文件 %FAI_RCON_PASSWORD_FILE%
)
set "RCON_PW="
set /p RCON_PW=<"%FAI_RCON_PASSWORD_FILE%"
if "%RCON_PW%"=="" (
  echo RCON 密码文件为空或无法读取: %FAI_RCON_PASSWORD_FILE%
  exit /b 1
)

echo 存档      %SAVE%
echo 游戏端口  %GAME_PORT%（UDP，联机玩家连这个）
echo RCON      127.0.0.1:%RCON_PORT%（只监听本机）
"%EXE%" --start-server "%SAVE%" --port %GAME_PORT% --rcon-bind 127.0.0.1:%RCON_PORT% --rcon-password "%RCON_PW%"
endlocal

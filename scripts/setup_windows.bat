@echo off
chcp 65001 >nul
setlocal EnableExtensions

rem Factorio AI Commander Windows 一键引导脚本（可直接双击运行，无需懂命令行）
rem 自动完成：检测 Python 3.11+ -> 创建 .venv -> 安装依赖 -> 运行 fai setup -> 结束暂停

cd /d "%~dp0.."
set "ROOT=%CD%"
set "NO_PAUSE=0"
if /I "%CI%"=="true" set "NO_PAUSE=1"

rem 逐个解析参数：过滤掉本脚本专用的 --no-pause，并安全保留含空格/括号的路径（如 Program Files (x86)）
set "PASS_ARGS="
:parse_args
if "%~1"=="" goto :args_done
if /I "%~1"=="--no-pause" (
  set "NO_PAUSE=1"
  shift
  goto :parse_args
)
if /I "%~1"=="--yes" set "NO_PAUSE=1"
if /I "%~1"=="-y" set "NO_PAUSE=1"
set "ARG=%~1"
set "PASS_ARGS=%PASS_ARGS% "%ARG%""
shift
goto :parse_args
:args_done

echo ========================================================
echo   Factorio AI Commander - Windows 一键安装引导
echo   项目目录: %ROOT%
echo ========================================================
echo.

rem 1. 检测 Python 3.11+（优先 py -3，其次 python / python3）
set "PY_CMD="
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
if not errorlevel 1 (
  set "PY_CMD=py -3"
)
if not defined PY_CMD (
  python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
  if not errorlevel 1 (
    set "PY_CMD=python"
  )
)
if not defined PY_CMD (
  python3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
  if not errorlevel 1 (
    set "PY_CMD=python3"
  )
)

if not defined PY_CMD (
  echo [FAIL] 未检测到 Python 3.11 或更高版本。
  echo        请先前往 https://www.python.org/downloads/ 下载安装 Python 3.11+
  echo        （安装界面务必勾选 "Add python.exe to PATH"），安装完重新双击本脚本即可。
  goto :fail
)

for /f "delims=" %%V in ('%PY_CMD% -c "import sys; print(sys.version.split()[0])"') do set "PY_VER=%%V"
echo [OK] 检测到 Python %PY_VER% （%PY_CMD%）

rem 2. 创建或复用 .venv（校验 pip 可用，避免半残虚拟环境卡死后续运行）
set "VENV_PY=%ROOT%\.venv\Scripts\python.exe"
set "NEED_VENV=1"
if exist "%VENV_PY%" (
  "%VENV_PY%" -m pip --version >nul 2>&1
  if not errorlevel 1 set "NEED_VENV=0"
)
if "%NEED_VENV%"=="1" (
  echo [..] 正在创建隔离虚拟环境 .venv ...
  %PY_CMD% -m venv --clear "%ROOT%\.venv"
  if errorlevel 1 (
    echo [FAIL] 创建 .venv 失败，请确认 Python 安装完整且当前目录可写。
    goto :fail
  )
  echo [OK] 虚拟环境 .venv 创建完成。
) else (
  echo [OK] 复用已有虚拟环境 .venv。
)

rem 3. 安装项目及核心依赖
echo [..] 正在安装依赖（首次运行约需 15-60 秒）...
"%VENV_PY%" -m pip install -e "%ROOT%"
if errorlevel 1 (
  echo [FAIL] 依赖安装失败，请检查网络连接或 pip 镜像源后重试。
  goto :fail
)
echo [OK] 依赖与 fai 命令安装完成。
echo.

rem 4. 运行一键配置向导 fai setup
set "FAI_EXE=%ROOT%\.venv\Scripts\fai.exe"
if exist "%FAI_EXE%" (
  "%FAI_EXE%" setup%PASS_ARGS%
) else (
  "%VENV_PY%" -m server.interface.cli setup%PASS_ARGS%
)
if errorlevel 1 (
  echo.
  echo [FAIL] fai setup 执行未完成，请按上方提示检查后重试。
  goto :fail
)

echo.
echo ========================================================
echo   安装配置完成！后续可随时在项目目录运行：
echo     .venv\Scripts\fai.exe doctor    （检查游戏 RCON 连通性）
echo     .venv\Scripts\fai.exe pack-mod  （打包官方格式 Mod zip）
echo ========================================================
if "%NO_PAUSE%"=="0" pause
endlocal
exit /b 0

:fail
echo.
if "%NO_PAUSE%"=="0" pause
endlocal
exit /b 1

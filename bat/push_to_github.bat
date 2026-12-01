@echo off
rem Pushes every change in the project folder to GitHub. Run it on the PC where you edit the code.
rem Usage: double-click, or  push_to_github.bat "what I changed"
rem Your database, data folder, backups and .venv are never uploaded (see .gitignore).
setlocal EnableDelayedExpansion
call "%~dp0config.bat"
cd /d "%~dp0.."

where git >nul 2>nul
if errorlevel 1 (
  echo Git is not installed. Get it from https://git-scm.com/download/win then run this file again.
  goto end
)

if not exist ".git" (
  echo Setting up git in this folder...
  git init
  git symbolic-ref HEAD refs/heads/%BRANCH%
)
git remote get-url origin >nul 2>nul
if errorlevel 1 (
  git remote add origin %REPO%
) else (
  git remote set-url origin %REPO%
)

for /f "delims=" %%a in ('git config user.name') do set "GN=%%a"
for /f "delims=" %%a in ('git config user.email') do set "GE=%%a"
if not defined GN (
  set /p GN=Your name for commits: 
  git config user.name "!GN!"
)
if not defined GE (
  set /p GE=Your email for commits: 
  git config user.email "!GE!"
)

git add -A
rem Safety net: refuse to upload live data
git ls-files | findstr /i /r "\.db$ \.db-wal$ ^data/ ^backups/ ^\.venv/" >nul
if not errorlevel 1 (
  echo.
  echo STOPPED: database, backup or data files are tracked by git. They must never be uploaded.
  echo Run:  git rm -r --cached data backups psx_autopilot.db   then run this file again.
  goto end
)

set "MSG=%~1"
if not defined MSG (
  for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd_HH-mm"') do set "MSG=Update %%d"
)
git diff --cached --quiet
if errorlevel 1 (
  git commit -m "!MSG!"
  if errorlevel 1 goto fail
) else (
  echo No new changes to commit.
)

echo.
echo Checking GitHub...
git ls-remote --exit-code --heads origin %BRANCH% >nul 2>nul
if not errorlevel 1 (
  git fetch origin %BRANCH%
  git merge-base --is-ancestor origin/%BRANCH% HEAD >nul 2>nul
  if errorlevel 1 (
    echo GitHub has commits that this folder does not have. Trying to combine them...
    git pull --rebase --allow-unrelated-histories origin %BRANCH%
    if errorlevel 1 (
      git rebase --abort >nul 2>nul
      echo.
      echo The two versions conflict. If the GitHub repository only holds a starter README and
      echo you want THIS folder to replace it, answer Y below. Otherwise answer N and ask for help.
      choice /m "Replace the GitHub copy with this folder"
      if errorlevel 2 goto end
      git push -u origin %BRANCH% --force-with-lease
      if errorlevel 1 goto fail
      goto done
    )
  )
)
git push -u origin %BRANCH%
if errorlevel 1 goto fail

:done
echo.
echo Done. GitHub now has the latest code. On the production PC open bat\control.bat and choose 8 (Pull latest and restart).
goto end

:fail
echo.
echo Push failed. If a sign-in window appeared, sign in to GitHub and run this file again.
echo If it asks for a password, use a Personal Access Token (GitHub > Settings > Developer settings).
:end
pause

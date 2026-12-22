@echo off
REM Sustituir <USUARIO>@<IP_SERVIDOR> por el usuario e IP de tu VM en Google Cloud
start "" cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8080"
ssh -N -L 8080:127.0.0.1:8080 <USUARIO>@<IP_SERVIDOR>

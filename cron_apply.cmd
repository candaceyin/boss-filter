@echo off
cd /d "%~dp0"
echo [%date% %time%] morning apply start >> data\cron.log
call run.cmd --apply >> data\cron.log 2>&1
echo [%date% %time%] morning apply end >> data\cron.log

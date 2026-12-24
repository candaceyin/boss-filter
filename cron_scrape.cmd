@echo off
cd /d "%~dp0"
echo [%date% %time%] nightly scrape start >> data\cron.log
call run.cmd --max-jobs 120 >> data\cron.log 2>&1
echo [%date% %time%] nightly scrape end >> data\cron.log

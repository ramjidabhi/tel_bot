#!/usr/bin/env bash
set -euo pipefail

cd /mnt/d/ads
/usr/bin/python3 /mnt/d/ads/telegram_daily_quiz_bot.py >> /mnt/d/ads/bot.log 2>&1

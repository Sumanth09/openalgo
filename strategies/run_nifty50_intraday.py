#!/usr/bin/env python3
"""Weekday launcher for the NIFTY50 intraday paper strategy (Asia/Kolkata)."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler
from nifty50_intraday_upstox_paper import main as run_intraday

STATE_DIR = Path(os.getenv("NIFTY50_STATE_DIR", "/home/container/data"))
STATE_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=STATE_DIR / "nifty50_intraday_scheduler.log",
    level=logging.INFO,
    format="%(asctime)s IST | %(levelname)s | %(message)s",
)

def guarded_run():
    logging.info("Launching NIFTY50 intraday paper strategy.")
    try:
        run_intraday()
        logging.info("Intraday strategy session ended.")
    except Exception:
        logging.exception("Intraday strategy session failed.")

scheduler = BlockingScheduler(timezone=ZoneInfo("Asia/Kolkata"))
scheduler.add_job(
    guarded_run,
    trigger="cron",
    day_of_week="mon-fri",
    hour=9,
    minute=0,
    id="nifty50_intraday_paper",
    replace_existing=True,
    max_instances=1,
    coalesce=True,
    misfire_grace_time=3600,
)
logging.info("NIFTY50 intraday scheduler active; weekdays at 09:00 IST.")
scheduler.start()

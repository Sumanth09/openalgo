#!/usr/bin/env python3
"""Daily scheduler for the NIFTY500 Swing Signal Engine (Asia/Kolkata)."""
from __future__ import annotations

import logging
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.blocking import BlockingScheduler

from nifty500_swing_openalgo import main as run_strategy

TZ = ZoneInfo("Asia/Kolkata")
STATE_DIR = Path(os.getenv("NIFTY500_STATE_DIR", "/home/container/data"))
STATE_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=STATE_DIR / "nifty500_scheduler.log",
    level=logging.INFO,
    format="%(asctime)s IST | %(levelname)s | %(message)s",
)

def guarded_run():
    logging.info("Starting scheduled NIFTY500 Swing Signal Engine run.")
    try:
        run_strategy()
        logging.info("Strategy run completed.")
    except Exception:
        logging.exception("Strategy run failed; scheduler will remain active.")

scheduler = BlockingScheduler(timezone=TZ)
scheduler.add_job(
    guarded_run,
    trigger="cron",
    day_of_week="mon-fri",
    hour=16,
    minute=30,
    id="nifty500_swing_daily",
    replace_existing=True,
    max_instances=1,
    coalesce=True,
    misfire_grace_time=3600,
)
logging.info("NIFTY500 Swing Signal Engine scheduler started; weekdays at 16:30 IST.")
scheduler.start()

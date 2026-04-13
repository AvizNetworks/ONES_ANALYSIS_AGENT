"""
Scheduler
----------
Runs the monitoring agent every day at the configured time (default 10:00 AM).

Usage:
    python scheduler.py          # start the scheduler (keeps running)
    python scheduler.py --now    # run immediately then keep scheduling

Run this in the background:
    nohup python scheduler.py > scheduler.log 2>&1 &

Or use the macOS launchd plist (see setup instructions in README).
"""

import argparse
import logging
import sys
import time

import schedule

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("scheduler.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("aviz.scheduler")


def job():
    log.info("Scheduler triggered — starting monitoring run")
    try:
        from main import run
        run(dry_run=False)
    except Exception as e:
        log.error("Monitoring run failed: %s", e, exc_info=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--now", action="store_true", help="Run immediately before scheduling")
    args = parser.parse_args()

    import config
    run_time = config.REPORT_TIME   # e.g. "10:00"

    log.info("Aviz Monitor Scheduler started — daily run at %s", run_time)
    schedule.every().day.at(run_time).do(job)

    if args.now:
        log.info("--now flag set, running immediately...")
        job()

    while True:
        schedule.run_pending()
        time.sleep(30)

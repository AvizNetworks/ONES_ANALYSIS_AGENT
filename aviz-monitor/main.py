"""
Aviz Networks Monitor — Orchestrator
--------------------------------------
Runs all agents in sequence and posts the report to Slack.
Can be invoked directly (python main.py) or by the scheduler.

Usage:
    python main.py              # run immediately
    python main.py --dry-run    # run but don't post to Slack (for testing)
"""

import argparse
import logging
import sys
import os
from datetime import datetime
from pathlib import Path

# ── Logging setup ─────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("aviz_monitor.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("aviz.main")


def run(dry_run: bool = False):
    log.info("=" * 60)
    log.info("Aviz Monitor run started at %s", datetime.now().isoformat())
    log.info("=" * 60)

    # ── Import config ─────────────────────────────────────────────────────────
    import config

    # Validate required config
    missing = _check_config(config, dry_run)
    if missing:
        log.error("Missing required config values: %s", ", ".join(missing))
        log.error("Please fill in config.py before running.")
        sys.exit(1)

    # ── Step 1: AI-guided browser exploration ────────────────────────────────
    log.info("STEP 1/3 — AI-guided recursive browser exploration...")
    from agents.browser_agent import explore_app
    try:
        screenshot_results = explore_app(config)
        successes = sum(1 for r in screenshot_results if not r.get("error"))
        failures  = sum(1 for r in screenshot_results if r.get("error"))
        by_depth  = {}
        for r in screenshot_results:
            by_depth.setdefault(r.get("depth", 0), 0)
            by_depth[r.get("depth", 0)] += 1
        log.info("Exploration done: %d pages captured, %d failed | depth breakdown: %s",
                 successes, failures, by_depth)
    except Exception as e:
        log.error("Browser agent crashed: %s", e, exc_info=True)
        screenshot_results = []

    # ── Step 2: SSH server metrics ────────────────────────────────────────────
    log.info("STEP 2/3 — Collecting server metrics via SSH...")
    from agents.ssh_monitor import collect_server_metrics
    try:
        ssh_metrics = collect_server_metrics(config)
        if ssh_metrics.get("error"):
            log.warning("SSH monitoring partial failure: %s", ssh_metrics["error"])
        else:
            log.info(
                "SSH done: %d containers, %d anomalies detected",
                len(ssh_metrics["containers"]),
                len(ssh_metrics["anomalies"]),
            )
    except Exception as e:
        log.error("SSH monitor crashed: %s", e, exc_info=True)
        ssh_metrics = {"containers": [], "stats": [], "memory": {}, "disk": [],
                       "logs": {}, "raw": {}, "anomalies": [],
                       "error": f"Agent crashed: {e}"}

    # ── Step 3: AI Analysis ───────────────────────────────────────────────────
    log.info("STEP 3/3 — Running Claude AI analysis...")
    from agents.analyzer import analyze
    try:
        analysis = analyze(screenshot_results, ssh_metrics)
        log.info("Analysis complete — Status: %s", analysis["overall_status"])
        log.info("Summary: %s", analysis["summary"])
    except Exception as e:
        log.error("Analyzer crashed: %s", e, exc_info=True)
        analysis = {
            "overall_status": "UNKNOWN",
            "summary": f"Analysis failed due to error: {e}",
            "platform_findings": ssh_metrics.get("anomalies", []),
            "network_summary": [],
            "recommendations": ["Check aviz_monitor.log for errors."],
            "raw_response": str(e),
        }

    # Attach SSH raw outputs to analysis so the reporter can include them
    analysis["ssh_raw"] = ssh_metrics.get("raw", {})

    # ── Post to Slack ─────────────────────────────────────────────────────────
    if dry_run:
        log.info("[DRY RUN] Skipping Slack post. Analysis result:")
        _print_analysis(analysis)
    else:
        log.info("Posting report to Slack channel: %s", config.SLACK_CHANNEL)
        from reporter.slack_reporter import post_report
        try:
            post_report(analysis, screenshot_results, config)
            log.info("Slack report posted successfully.")
        except Exception as e:
            log.error("Slack post failed: %s", e, exc_info=True)

    log.info("Run complete.")
    return analysis


def _check_config(config, dry_run: bool) -> list[str]:
    missing = []
    if config.APP_URL == "":
        missing.append("APP_URL")
    if config.SSH_HOST == "FILL_ME":
        log.warning("SSH_HOST not configured — server metrics will be skipped")
    if not dry_run:
        if config.SLACK_BOT_TOKEN == "FILL_ME":
            missing.append("SLACK_BOT_TOKEN")
        if config.SLACK_CHANNEL == "FILL_ME":
            missing.append("SLACK_CHANNEL")
    return missing


def _print_analysis(analysis: dict):
    print("\n" + "=" * 60)
    print(f"OVERALL STATUS: {analysis['overall_status']}")
    print(f"\nSUMMARY:\n{analysis['summary']}")
    if analysis.get("platform_findings"):
        print("\nONES PLATFORM FINDINGS:")
        for p in analysis["platform_findings"]:
            print(f"  • {p}")
    if analysis.get("network_summary"):
        print("\nNETWORK STATUS (observed by ONES):")
        for s in analysis["network_summary"]:
            print(f"  • {s}")
    if analysis.get("recommendations"):
        print("\nRECOMMENDATIONS:")
        for i, r in enumerate(analysis["recommendations"], 1):
            print(f"  {i}. {r}")
    print("=" * 60 + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aviz Networks Monitor Agent")
    parser.add_argument("--dry-run", action="store_true",
                        help="Run all agents but skip posting to Slack (for testing)")
    args = parser.parse_args()
    run(dry_run=args.dry_run)

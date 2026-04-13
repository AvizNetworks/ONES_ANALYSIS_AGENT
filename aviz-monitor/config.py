"""
Central configuration for the Aviz Networks Monitor Agent.
Fill in all values before running.
"""

# ─── App Credentials ──────────────────────────────────────────────────────────
APP_URL = "https://demo.aviznetworks.com"
APP_USERNAME = "superadmin"
APP_PASSWORD = "OnesAviz@123"

# Pages to screenshot (path → human-readable label)
# The agent will also auto-discover sidebar links at runtime.
PAGES = {
    "/overview":   "Overview",
    "/devices":    "Devices",
    "/topology":   "Topology",
    "/telemetry":  "Telemetry / Streaming",
    "/alerts":     "Alerts",
    "/analytics":  "Analytics",
    "/fabric":     "Fabric",
    "/settings":   "Settings",
}

# Known URL overrides — when Claude guesses a wrong URL for a nav label,
# these take precedence. Keys are lowercase label substrings.
KNOWN_PAGE_URLS = {
    "alert rules": "/analyze/rules",
}

# Special pages that need custom handling after visiting
# "admin_view" is a sidebar toggle on top of overview — visit, snap, go back
ADMIN_VIEW_URL = "/overview?admin_sidebar=true"
ADMIN_VIEW_RETURN_URL = "/overview"

# ─── SSH / Server ─────────────────────────────────────────────────────────────
SSH_HOST = "10.20.0.37"
SSH_PORT = 22
SSH_USER = "aviz"
SSH_PASSWORD = "Ones-%121923>"
SSH_KEY_PATH = ""             # using password auth

# Thresholds for anomaly detection
DOCKER_MEMORY_WARNING_PERCENT = 85   # alert if any container uses >85% of its limit
HOST_MEMORY_WARNING_PERCENT   = 90   # alert if host RAM >90% used
HOST_DISK_WARNING_PERCENT     = 85   # alert if any disk partition >85% used

# ─── Slack ────────────────────────────────────────────────────────────────────
SLACK_BOT_TOKEN = ""   # set here or in env var SLACK_BOT_TOKEN
SLACK_CHANNEL   = "#documents"

# ─── AI (Claude API — direct vision analysis) ────────────────────────────────
ANTHROPIC_API_KEY = ""   # set here or in env var ANTHROPIC_API_KEY

# ─── Schedule ─────────────────────────────────────────────────────────────────
REPORT_TIME = "10:00"         # 24-h local time to send the daily report

# ─── Misc ─────────────────────────────────────────────────────────────────────
SCREENSHOT_DIR = "screenshots"   # relative to project root
HEADLESS_BROWSER = True

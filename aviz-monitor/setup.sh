#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# Aviz Monitor — One-time setup script
# Run this once from the aviz-monitor directory: bash setup.sh
# ─────────────────────────────────────────────────────────────────────────────
set -e

echo "=== Aviz Monitor Setup ==="

# 1. Python virtual environment
echo ""
echo "[1/4] Creating Python virtual environment..."
python3 -m venv venv
source venv/bin/activate

# 2. Install Python dependencies
echo ""
echo "[2/4] Installing Python dependencies..."
pip install --upgrade pip -q
pip install -r requirements.txt -q

# 3. Install Playwright browser (Chromium)
echo ""
echo "[3/4] Installing Playwright Chromium..."
playwright install chromium

echo ""
echo "[4/4] Setup complete!"
echo ""
echo "──────────────────────────────────────────────────────────"
echo "NEXT STEPS:"
echo ""
echo "  1. Edit config.py and fill in:"
echo "       SSH_HOST, SSH_USER, SSH_PASSWORD (or SSH_KEY_PATH)"
echo "       SLACK_BOT_TOKEN, SLACK_CHANNEL"
echo "       ANTHROPIC_API_KEY  (or: export ANTHROPIC_API_KEY=sk-ant-...)"
echo ""
echo "  2. Test with a dry run (no Slack post):"
echo "       source venv/bin/activate"
echo "       python main.py --dry-run"
echo ""
echo "  3. Test with a real Slack post:"
echo "       python main.py"
echo ""
echo "  4. Start the daily scheduler (10 AM):"
echo "       nohup python scheduler.py > scheduler.log 2>&1 &"
echo "       echo \$! > scheduler.pid"
echo ""
echo "  5. To run immediately AND keep scheduling:"
echo "       python scheduler.py --now &"
echo ""
echo "  To stop the scheduler:"
echo "       kill \$(cat scheduler.pid)"
echo "──────────────────────────────────────────────────────────"

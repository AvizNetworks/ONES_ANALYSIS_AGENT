"""
Slack Reporter
---------------
Posts the daily monitoring report to a Slack channel including:
  - A rich formatted summary block with status emoji
  - Per-page screenshot images uploaded to the channel
  - Server metrics and anomalies
  - Recommendations
"""

import logging
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

log = logging.getLogger(__name__)

# Status → emoji + color mapping
STATUS_META = {
    "HEALTHY":  {"emoji": ":white_check_mark:", "color": "#2eb886"},
    "WARNING":  {"emoji": ":warning:",           "color": "#daa520"},
    "CRITICAL": {"emoji": ":red_circle:",        "color": "#e01e5a"},
}


def post_report(analysis: dict, screenshot_results: list[dict], config):
    """
    Post the full monitoring report to Slack.

    Args:
        analysis:           Output from analyzer.analyze()
        screenshot_results: Output from screenshot_agent.capture_all_pages()
        config:             Project config module
    """
    client = WebClient(token=config.SLACK_BOT_TOKEN)
    channel = _resolve_channel_id(client, config.SLACK_CHANNEL)
    now = datetime.now().strftime("%A, %B %d %Y at %I:%M %p")
    status = analysis.get("overall_status", "UNKNOWN")
    meta = STATUS_META.get(status, {"emoji": ":question:", "color": "#aaaaaa"})
    domain = urlparse(config.APP_URL).netloc or config.APP_URL

    # ── 1. Post the main text report ─────────────────────────────────────────
    blocks = _build_report_blocks(analysis, now, meta, domain)
    try:
        resp = client.chat_postMessage(
            channel=channel,
            text=f"{meta['emoji']} {domain} Daily Health Report — {status}",
            blocks=blocks,
        )
        thread_ts = resp["ts"]   # reply screenshots in thread
        log.info("Main report posted to %s (ts=%s)", channel, thread_ts)
    except SlackApiError as e:
        log.warning("Blocks post failed (%s), falling back to plain text", e.response["error"])
        # Fallback: post as plain text
        try:
            plain = _build_plain_text(analysis, now, meta, domain)
            resp = client.chat_postMessage(channel=channel, text=plain)
            thread_ts = resp["ts"]
            log.info("Plain text report posted to %s", channel)
        except SlackApiError as e2:
            log.error("Plain text post also failed: %s", e2.response["error"])
            return

    # ── 2. Upload screenshots as a thread reply ───────────────────────────────
    valid = [r for r in screenshot_results if r.get("screenshot_path") and not r.get("error")]
    if valid:
        try:
            client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=f":camera: *Dashboard Screenshots* ({len(valid)} pages)",
            )
        except SlackApiError:
            pass

        for r in valid:
            _upload_screenshot(client, channel, r, thread_ts)

    # ── 3. Post SSH raw server data in thread ────────────────────────────────
    ssh_raw = analysis.get("ssh_raw", {})
    if ssh_raw:
        _post_ssh_raw(client, channel, ssh_raw, thread_ts)

    log.info("Report posted successfully.")


def _resolve_channel_id(client: WebClient, channel: str) -> str:
    """Convert #channel-name to channel ID if needed."""
    if not channel.startswith("#"):
        return channel  # already an ID
    name = channel.lstrip("#")
    try:
        for resp in client.conversations_list(types="public_channel,private_channel", limit=200):
            for ch in resp["channels"]:
                if ch["name"] == name:
                    return ch["id"]
    except SlackApiError:
        pass
    return channel  # fallback


def _post_ssh_raw(client: WebClient, channel: str, ssh_raw: dict, thread_ts: str):
    """Post raw SSH command outputs as a code-block thread reply."""
    sections = [
        ("docker ps -a",             ssh_raw.get("docker_ps", "")),
        ("docker stats --no-stream", ssh_raw.get("docker_stats", "")),
        ("docker inspect (restarts/OOM)", ssh_raw.get("docker_inspect", "")),
        ("docker health checks",     ssh_raw.get("docker_health", "")),
        ("docker top consumers",     ssh_raw.get("docker_top_consumers", "")),
        ("docker system df",         ssh_raw.get("docker_disk", "")),
        ("free -m",                  ssh_raw.get("memory", "")),
        ("swapon",                   ssh_raw.get("swap", "")),
        ("df -h",                    ssh_raw.get("disk", "")),
        ("uptime",                   ssh_raw.get("uptime", "")),
        ("top -b -n 1 | head -30",  ssh_raw.get("top", "")),
    ]
    lines = [":computer: *Server Snapshot (SSH)*"]
    for title, output in sections:
        if not output:
            continue
        lines.append(f"\n*`{title}`*")
        lines.append(f"```{output[:1800]}```")  # Slack code-block, capped per section

    text = "\n".join(lines)
    try:
        client.chat_postMessage(
            channel=channel,
            thread_ts=thread_ts,
            text=text,
        )
        log.info("SSH raw data posted to thread")
    except SlackApiError as e:
        log.warning("SSH raw data post failed: %s", e.response.get("error", e))


def _upload_screenshot(client: WebClient, channel: str, r: dict, thread_ts: str):
    path = r["screenshot_path"]
    label = r["label"]
    if not os.path.exists(path):
        return
    try:
        client.files_upload_v2(
            channel=channel,
            thread_ts=thread_ts,
            file=path,
            filename=Path(path).name,
            title=label,
            initial_comment=f"*{label}* (`{r['screenshot_path']}`)",
        )
        log.info("  Uploaded screenshot: %s", label)
    except SlackApiError as e:
        log.warning("  Screenshot upload failed for %s: %s", label, e.response.get("error", e))


def _md_to_slack(text: str) -> str:
    """Convert Markdown formatting to Slack mrkdwn.

    - **bold** → *bold*
    - ### headings → *heading*
    - [text](url) → <url|text>
    - `code` stays as-is (Slack supports it)
    - ```code``` stays as-is
    """
    import re as _re
    # Protect code blocks from being mangled
    code_blocks = []
    def _stash_code(m):
        code_blocks.append(m.group(0))
        return f"\x00CB{len(code_blocks)-1}\x00"
    text = _re.sub(r"```.*?```", _stash_code, text, flags=_re.DOTALL)
    text = _re.sub(r"`[^`]+`", _stash_code, text, flags=_re.DOTALL)

    # **bold** or __bold__ → *bold*
    text = _re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = _re.sub(r"__(.+?)__", r"*\1*", text)

    # ### heading → *heading*
    text = _re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", text, flags=_re.MULTILINE)

    # [text](url) → <url|text>
    text = _re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<\2|\1>", text)

    # Restore code blocks
    for i, cb in enumerate(code_blocks):
        text = text.replace(f"\x00CB{i}\x00", cb)

    return text


def _trunc(text: str, limit: int = 2900) -> str:
    """Convert Markdown→Slack mrkdwn, then truncate to block limit."""
    text = _md_to_slack(text)
    text = text.lstrip("*").lstrip("\n").strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _build_plain_text(analysis: dict, timestamp: str, meta: dict, domain: str = "Aviz Networks") -> str:
    status = analysis.get("overall_status", "UNKNOWN")
    summary = _trunc(analysis.get("summary", ""), 1000)
    lines = [
        f"{meta['emoji']} *{domain} Daily Health Report* — `{status}`",
        f"_{timestamp}_",
        "",
        f"*Summary:* {summary}",
        "",
    ]
    for f in analysis.get("platform_findings", [])[:5]:
        lines.append(f"• {_md_to_slack(f)}")
    for r in analysis.get("recommendations", [])[:5]:
        lines.append(f"• {_md_to_slack(r)}")
    return "\n".join(lines)


def _section_blocks(header: str, items: list[str], number: bool = False,
                    char_limit: int = 2800) -> list[dict]:
    """Build one or more Slack section blocks from a list of bullet items.

    Splits across multiple blocks if the combined text would exceed
    Slack's 3000-char section limit.  Each item gets Markdown→Slack
    conversion applied.
    """
    blocks: list[dict] = []
    current_lines: list[str] = []
    current_len = 0
    header_added = False

    for i, raw_item in enumerate(items):
        item = _md_to_slack(raw_item)
        prefix = f"{i+1}. " if number else "• "
        line = f"{prefix}{item}"

        # If adding this line would bust the limit, flush
        if current_len + len(line) + 1 > char_limit and current_lines:
            hdr = header if not header_added else f"{header} _(cont.)_"
            header_added = True
            text = f"{hdr}\n" + "\n".join(current_lines)
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
            current_lines = []
            current_len = 0

        current_lines.append(line)
        current_len += len(line) + 1

    # Flush remaining
    if current_lines:
        hdr = header if not header_added else f"{header} _(cont.)_"
        text = f"{hdr}\n" + "\n".join(current_lines)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})

    return blocks


def _build_report_blocks(analysis: dict, timestamp: str, meta: dict, domain: str = "Aviz Networks") -> list:
    status = analysis.get("overall_status", "UNKNOWN")
    summary = analysis.get("summary", "No summary available.")
    platform_findings = analysis.get("platform_findings", [])
    network_summary = analysis.get("network_summary", [])
    recommendations = analysis.get("recommendations", [])

    blocks = []

    # ── Header ────────────────────────────────────────────────────────────────
    blocks.append({
        "type": "header",
        "text": {
            "type": "plain_text",
            "text": f"{meta['emoji']} {domain} Daily Health Report",
            "emoji": True,
        },
    })

    blocks.append({
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": f":clock10: Generated on {timestamp}"}],
    })

    blocks.append({"type": "divider"})

    # ── Overall status ────────────────────────────────────────────────────────
    blocks.append({
        "type": "section",
        "fields": [
            {"type": "mrkdwn", "text": f"*Overall Status:*\n{meta['emoji']} `{status}`"},
        ],
    })

    # ── Summary ───────────────────────────────────────────────────────────────
    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": f"*Summary*\n{_trunc(summary, 2900)}"},
    })

    blocks.append({"type": "divider"})

    # ── ONES Platform findings ────────────────────────────────────────────────
    if platform_findings:
        blocks += _section_blocks(":rotating_light: *ONES Platform Findings*", platform_findings)
    else:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": ":white_check_mark: *ONES Platform* — All containers healthy, server resources normal, UI functional."},
        })

    blocks.append({"type": "divider"})

    # ── Network status (informational) ─────────────────────────────────────────
    if network_summary:
        blocks += _section_blocks(":satellite: *Network Status (observed by ONES)*", network_summary)

    blocks.append({"type": "divider"})

    # ── Recommendations ───────────────────────────────────────────────────────
    if recommendations and recommendations != ["No action required."]:
        blocks += _section_blocks(":bulb: *Recommended Actions*", recommendations, number=True)
    else:
        blocks.append({
            "type": "section",
            "text": {"type": "mrkdwn", "text": ":bulb: *Recommended Actions* — No action required."},
        })

    # ── Footer ────────────────────────────────────────────────────────────────
    blocks.append({
        "type": "context",
        "elements": [
            {
                "type": "mrkdwn",
                "text": f":robot_face: Report generated by Aviz Monitor AI Agent · Monitoring {domain} · Screenshots in thread :thread:",
            }
        ],
    })

    return blocks

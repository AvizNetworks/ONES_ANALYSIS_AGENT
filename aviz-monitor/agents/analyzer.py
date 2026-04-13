"""
AI Analyzer Agent  (Claude API — direct vision)
-------------------------------------------------
Sends all captured screenshots + server metrics to Claude via the
Anthropic Python SDK.  No CLI subprocess, no 180s timeout.

Requires:
  config.ANTHROPIC_API_KEY  (or env var ANTHROPIC_API_KEY)
"""

import base64
import logging
import os
import re
from pathlib import Path

import anthropic

log = logging.getLogger(__name__)

MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 8192          # plenty for the structured report
MAX_SCREENSHOTS = 60       # safety cap — 42 is our current high-water mark


# ─── Main entry point ─────────────────────────────────────────────────────────

def analyze(screenshot_results: list[dict], ssh_metrics: dict) -> dict:
    """
    Analyze dashboard screenshots + server metrics via Claude API (vision).

    Returns:
        {
          "overall_status":  "HEALTHY" | "WARNING" | "CRITICAL",
          "summary":         str,
          "page_analyses":   list[str],
          "server_findings": list[str],
          "recommendations": list[str],
          "raw_response":    str,
        }
    """
    # Resolve API key (config.py takes precedence over env)
    try:
        import config as _cfg
        api_key = getattr(_cfg, "ANTHROPIC_API_KEY", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    except ImportError:
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")

    if not api_key:
        log.warning("ANTHROPIC_API_KEY not set — falling back to rule-based analysis")
        return _rule_based_fallback(screenshot_results, ssh_metrics)

    client = anthropic.Anthropic(api_key=api_key)

    # ── Build multimodal message ──────────────────────────────────────────────
    content = []

    # 1. System context (text block)
    content.append({
        "type": "text",
        "text": (
            "You are a platform reliability engineer monitoring the health of the "
            "ONES platform itself — a network fabric management system built by Aviz Networks.\n\n"
            "CRITICAL DISTINCTION — read carefully:\n"
            "• The ONES platform MONITORS network switches in a data center.\n"
            "• Your job is to assess whether ONES (the monitoring platform) is healthy, NOT the switches it monitors.\n\n"
            "WHAT TO FLAG (ONES platform issues):\n"
            "  - ONES Docker containers that are down, restarting, or consuming abnormally high CPU/memory\n"
            "  - ONES server resource issues: high CPU load, memory pressure, swap exhaustion, disk full\n"
            "  - ONES UI issues: pages failing to load, 404 errors, login failures, broken pages\n"
            "  - ONES data connectors (Slack, ServiceNow, Zendesk) that are inactive/broken\n"
            "  - ONES data pipeline issues: devices not streaming telemetry TO ONES (this means ONES can't do its job)\n"
            "  - ONES application errors visible in the UI or server process anomalies\n\n"
            "WHAT IS NORMAL / NOT A CONCERN (network device issues detected BY ONES):\n"
            "  - Switch health issues (unhealthy devices, high CPU on switches, faulty fans/PSUs on switches)\n"
            "    → ONES detecting these means it is WORKING CORRECTLY. Do NOT flag them as problems.\n"
            "  - Critical alerts about the network (link failures, BGP issues, hardware alerts on switches)\n"
            "    → These are the network's problems, not ONES' problems. Mention them only briefly as \"Network status observed by ONES\".\n"
            "  - Links down between switches, device temperature warnings, etc.\n"
            "    → Same — ONES is doing its job by detecting them.\n\n"
            "You will receive dashboard screenshots + server metrics collected via SSH.\n"
            "Focus your analysis on ONES platform health."
        ),
    })

    # 2. Screenshots — one label + image block per page
    valid = [r for r in screenshot_results
             if r.get("screenshot_path") and not r.get("error")]
    failed = [r for r in screenshot_results if r.get("error")]

    log.info("Loading %d screenshots for API submission...", min(len(valid), MAX_SCREENSHOTS))

    for r in valid[:MAX_SCREENSHOTS]:
        path = Path(r["screenshot_path"])
        if not path.exists():
            log.warning("Screenshot file missing: %s", path)
            continue
        try:
            img_b64 = base64.standard_b64encode(path.read_bytes()).decode()
        except Exception as e:
            log.warning("Could not read screenshot %s: %s", r["label"], e)
            continue

        depth_label = {0: "overview", 1: "section", 2: "sub-section",
                       3: "tab/detail", 4: "deep-detail"}.get(r.get("depth", 0), "page")

        content.append({
            "type": "text",
            "text": f"\n### {r['label']} ({depth_label}, url={r.get('url', '')})",
        })
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": img_b64},
        })

    if failed:
        content.append({
            "type": "text",
            "text": "\n### Pages that FAILED to capture:\n" +
                    "\n".join(f"- {r['label']}: {r['error']}" for r in failed),
        })

    # 3. Server metrics (text block)
    content.append({
        "type": "text",
        "text": "\n## Server Health Metrics (SSH)\n\n" + _format_server_metrics(ssh_metrics),
    })

    # 4. Output format instruction
    content.append({
        "type": "text",
        "text": (
            "\n## Your Task\n"
            "Assess the health of the ONES PLATFORM (not the network it monitors).\n"
            "Provide your analysis in this EXACT structure:\n\n"
            "OVERALL_STATUS: [HEALTHY / WARNING / CRITICAL]\n"
            "(Base this ONLY on ONES platform health — not on switch/device issues)\n\n"
            "SUMMARY:\n"
            "[2-3 sentence executive summary of the ONES platform health]\n\n"
            "PLATFORM_FINDINGS:\n"
            "[Bullet list of issues WITH THE ONES PLATFORM itself: container health, "
            "server CPU/memory/swap/disk, UI errors, broken pages, inactive connectors, "
            "data pipeline gaps (devices not streaming TO ONES). Write 'None' if all clear.]\n\n"
            "NETWORK_SUMMARY:\n"
            "[Brief 2-4 bullet informational summary of what ONES is observing about the network. "
            "E.g. '111 devices monitored, 108 in critical health, 27 active alerts, 108/666 links down'. "
            "Do NOT flag these as problems — they show ONES is functioning. Keep it factual and short.]\n\n"
            "RECOMMENDATIONS:\n"
            "[Numbered list of actions to improve ONES platform health ONLY. "
            "Do NOT recommend fixing switches/fans/PSUs — that's the network team's job. "
            "Focus on: restarting containers, tuning JVM heap, adding swap, fixing connectors, etc. "
            "Write 'No action required.' if ONES is healthy.]\n"
        ),
    })

    # ── Call the API ──────────────────────────────────────────────────────────
    try:
        log.info("Calling Claude API (%s) with %d screenshots...", MODEL, min(len(valid), MAX_SCREENSHOTS))
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            messages=[{"role": "user", "content": content}],
        )
        raw_text = response.content[0].text
        log.info("Claude API analysis complete (%d chars) | input_tokens=%s output_tokens=%s",
                 len(raw_text),
                 response.usage.input_tokens,
                 response.usage.output_tokens)
        return _parse_analysis(raw_text, ssh_metrics)

    except anthropic.APIStatusError as e:
        log.error("Claude API error %s: %s", e.status_code, e.message)
        return _rule_based_fallback(screenshot_results, ssh_metrics)
    except Exception as e:
        log.error("Claude API call failed: %s", e)
        return _rule_based_fallback(screenshot_results, ssh_metrics)


# ─── Server metrics formatter ─────────────────────────────────────────────────

def _format_server_metrics(m: dict) -> str:
    lines = []

    lines.append("### ONES Docker Containers")
    if m.get("containers"):
        for c in m["containers"]:
            lines.append(f"- {c['name']}: **{c['status']}** (image: {c['image']})")
    else:
        lines.append("- No container data available")

    lines.append("\n### ONES Docker Resource Usage (CPU / Memory / Network / Disk / PIDs)")
    if m.get("stats"):
        for s in m["stats"]:
            lines.append(
                f"- {s['name']}: CPU={s['cpu_perc']}  "
                f"MEM={s['mem_usage']} ({s['mem_perc']:.1f}%)  "
                f"NET={s['net_io']}  DISK={s['block_io']}  "
                f"PIDs={s.get('pids', '?')}"
            )
    else:
        lines.append("- No stats available")

    raw = m.get("raw", {})

    # Docker inspect: restart counts, OOM kills, started-at
    if raw.get("docker_inspect"):
        lines.append("\n### ONES Docker Inspect (Restarts, OOM Kills, Start Time)")
        lines.append("```")
        lines.append(raw["docker_inspect"][:3000])
        lines.append("```")

    # Docker health checks
    if raw.get("docker_health"):
        lines.append("\n### ONES Docker Health Check Status")
        lines.append("```")
        lines.append(raw["docker_health"][:1500])
        lines.append("```")

    # Docker top CPU consumers
    if raw.get("docker_top_consumers"):
        lines.append("\n### ONES Docker Top CPU/Memory Consumers")
        lines.append("```")
        lines.append(raw["docker_top_consumers"][:2000])
        lines.append("```")

    # Docker disk usage
    if raw.get("docker_disk"):
        lines.append("\n### Docker Disk Usage")
        lines.append("```")
        lines.append(raw["docker_disk"][:1000])
        lines.append("```")

    mem = m.get("memory", {})
    lines.append("\n### Host Memory & Swap")
    if mem:
        lines.append(
            f"- RAM: {mem.get('used_mb', '?')} MiB used / {mem.get('total_mb', '?')} MiB total "
            f"({mem.get('used_pct', '?')}% utilized)"
        )
        if mem.get("swap_total_mb"):
            lines.append(
                f"- Swap: {mem.get('swap_used_mb', '?')} MiB used / {mem.get('swap_total_mb', '?')} MiB total "
                f"({mem.get('swap_pct', '?')}% utilized) — free: {mem.get('swap_free_mb', '?')} MiB"
            )
    else:
        lines.append("- Memory info unavailable")

    lines.append("\n### Disk Usage")
    for d in m.get("disk", []):
        lines.append(f"- {d['mount']} ({d['filesystem']}): {d['use_pct']}% — {d['used']} / {d['size']}")

    if raw.get("uptime"):
        lines.append(f"\n### System Uptime\n{raw['uptime']}")

    if raw.get("top"):
        lines.append("\n### CPU / Process Snapshot (top)")
        lines.append("```")
        lines.append(raw["top"][:2000])
        lines.append("```")

    if m.get("anomalies"):
        lines.append("\n### Pre-detected ONES Platform Anomalies")
        for a in m["anomalies"]:
            lines.append(f"- ⚠️ {a}")

    if m.get("error"):
        lines.append(f"\n### SSH Error\n{m['error']}")

    return "\n".join(lines)


# ─── Response parser ──────────────────────────────────────────────────────────

def _parse_analysis(raw: str, ssh_metrics: dict) -> dict:
    def _extract(text, key):
        m = re.search(rf"{key}:\s*(.*?)(?=\n[A-Z_]{{3,}}:|$)", text, re.DOTALL | re.IGNORECASE)
        return m.group(1).strip() if m else ""

    def _bullets(text):
        lines = [l.lstrip("-•*123456789. ").strip() for l in text.splitlines() if l.strip()]
        return [l for l in lines if l]

    status_raw = _extract(raw, "OVERALL_STATUS").upper()
    status = "CRITICAL" if "CRITICAL" in status_raw else "WARNING" if "WARNING" in status_raw else "HEALTHY"

    return {
        "overall_status":  status,
        "summary":         _extract(raw, "SUMMARY"),
        "platform_findings": _bullets(_extract(raw, "PLATFORM_FINDINGS")) or ssh_metrics.get("anomalies", []),
        "network_summary":  _bullets(_extract(raw, "NETWORK_SUMMARY")),
        "recommendations": _bullets(_extract(raw, "RECOMMENDATIONS")),
        "raw_response":    raw,
    }


# ─── Rule-based fallback ──────────────────────────────────────────────────────

def _rule_based_fallback(screenshot_results: list[dict], ssh_metrics: dict) -> dict:
    anomalies = ssh_metrics.get("anomalies", [])
    failed_pages = [r for r in screenshot_results if r.get("error")]

    issues = list(anomalies)
    if failed_pages:
        issues += [f"Page '{r['label']}' failed to load: {r['error']}" for r in failed_pages]

    status = "CRITICAL" if len(issues) >= 3 else "WARNING" if issues else "HEALTHY"
    summary = (
        f"Rule-based analysis only (Claude API unavailable). "
        f"Found {len(issues)} ONES platform issue(s): {'; '.join(issues[:2]) if issues else 'none detected'}."
    )

    return {
        "overall_status":  status,
        "summary":         summary,
        "platform_findings": issues if issues else [],
        "network_summary":  [],
        "recommendations": issues if issues else ["No action required."],
        "raw_response":    "",
    }

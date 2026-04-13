"""
AI-Guided Recursive Browser Agent
------------------------------------
This is NOT a flat URL scraper. It works like a smart human tester:

  1. Login → screenshot the landing page
  2. Ask Claude: "What nav sections do you see?" → Claude returns the sidebar map
  3. Click into each section → screenshot
  4. Ask Claude: "Any sub-sections or device/alert lists to drill into?"
  5. Drill into every row of every list (devices, alerts, fabrics, etc.)
  6. Go as deep as the app allows, collecting a screenshot + label at every step

The result is a rich, hierarchical set of screenshots that covers far more
than a human engineer checking the app manually.
"""

import base64
import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path

import anthropic
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

log = logging.getLogger(__name__)

# ─── Claude API client ─────────────────────────────────────────────────────────

def _get_api_key() -> str:
    try:
        import config as _cfg
        return getattr(_cfg, "ANTHROPIC_API_KEY", "") or os.environ.get("ANTHROPIC_API_KEY", "")
    except ImportError:
        return os.environ.get("ANTHROPIC_API_KEY", "")

NAV_MODEL = "claude-sonnet-4-6"
NAV_MAX_TOKENS = 2048


# ─── Public entry point ───────────────────────────────────────────────────────

def explore_app(config) -> list[dict]:
    """
    Login and recursively explore the entire app guided by Claude vision.

    Returns list of:
      {
        "label":           str,   # e.g. "Monitor > Health > Edge-core-4387"
        "url":             str,
        "screenshot_path": str,
        "depth":           int,   # 0 = top-level, 1 = sub-page, 2 = device drill-down
        "error":           str | None,
      }
    """
    base_url = config.APP_URL.rstrip("/")
    out_dir = Path(config.SCREENSHOT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results = []
    visited_urls = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=config.HEADLESS_BROWSER)
        ctx = browser.new_context(
            viewport={"width": 1600, "height": 900},
            ignore_https_errors=True,
        )
        page = ctx.new_page()

        # ── Step 1: Login ─────────────────────────────────────────────────────
        log.info("Logging in to %s", base_url)
        _goto(page, base_url)
        _login(page, config.APP_USERNAME, config.APP_PASSWORD)
        log.info("Login complete → %s", page.url)

        # ── Step 2: Screenshot landing page ───────────────────────────────────
        landing = _snap(page, "Overview", out_dir, timestamp, depth=0)
        results.append(landing)
        visited_urls.add(page.url)

        # ── Step 3: Ask Claude what navigation sections exist ─────────────────
        log.info("Asking Claude to map top-level navigation...")
        nav_sections = _ask_claude_for_nav(landing["screenshot_path"], page.url)
        log.info("Claude found %d top-level sections: %s",
                 len(nav_sections), [s["label"] for s in nav_sections])

        # ── Step 4: Explore each section ──────────────────────────────────────
        # Stash config on _explore_section so URL-override logic can read it
        _explore_section._config = {
            "KNOWN_PAGE_URLS": getattr(config, "KNOWN_PAGE_URLS", {}),
            "ADMIN_VIEW_URL":   getattr(config, "ADMIN_VIEW_URL", ""),
            "ADMIN_VIEW_RETURN_URL": getattr(config, "ADMIN_VIEW_RETURN_URL", "/overview"),
        }
        for section in nav_sections:
            _explore_section(
                page, ctx, section, base_url, out_dir, timestamp,
                results, visited_urls, depth=1, max_depth=4,
            )

        browser.close()

    log.info("Exploration complete — %d pages captured", len(results))
    return results


# ─── Recursive section explorer ───────────────────────────────────────────────

def _explore_section(page, ctx, nav_item: dict, base_url: str,
                     out_dir: Path, timestamp: str,
                     results: list, visited_urls: set,
                     depth: int, max_depth: int):
    if depth > max_depth:
        return

    label = nav_item.get("label", "Unknown")
    url = nav_item.get("url", "")
    selector = nav_item.get("selector", "")

    # Apply known URL overrides (config.KNOWN_PAGE_URLS wins over Claude's guess)
    known_urls = getattr(_explore_section, "_config", {}).get("KNOWN_PAGE_URLS", {})
    for key, override_path in known_urls.items():
        if key in label.lower():
            url = override_path
            break

    # Check if this is the Admin View (toggle sidebar) — needs special handling
    is_admin_view = "admin" in label.lower() and "view" in label.lower()
    admin_view_url = getattr(_explore_section, "_config", {}).get("ADMIN_VIEW_URL", "")
    admin_return_url = getattr(_explore_section, "_config", {}).get("ADMIN_VIEW_RETURN_URL", "/overview")
    if is_admin_view and admin_view_url:
        url = admin_view_url

    # Navigate — two cases:
    #   URL-based: goto the URL (sidebar links, sub-pages)
    #   Selector-based: click a tab/pill that doesn't change the URL
    is_tab = not url or url == "#"  # selector-only = horizontal tab

    if not is_tab:
        full_url = url if url.startswith("http") else base_url + url
        if full_url in visited_urls:
            return
        visited_urls.add(full_url)
    # (tab dedup happens after clicking, using url+label key)

    log.info("%s Exploring: %s", "  " * depth, label)

    try:
        if not is_tab:
            _goto(page, full_url)
        elif selector:
            # Deduplicate tabs by label alone — sibling tabs share the same URL
            # so URL+label would produce different keys depending on which tab
            # was active when the parent page was analyzed.
            tab_key = "#tab=" + re.sub(r"\W+", "_", label.lower())
            if tab_key in visited_urls:
                return
            # Skip if the element exists but is disabled (e.g. time-range radio buttons)
            try:
                el = page.query_selector(selector)
                if el and not el.is_enabled():
                    log.info("%s Skipping disabled tab: %s", "  " * depth, label)
                    return
            except Exception:
                pass
            _click_selector(page, selector)
            _wait(page)
            visited_urls.add(tab_key)
        else:
            return
    except Exception as e:
        log.warning("%s Navigation failed for %s: %s", "  " * depth, label, e)
        return

    # Screenshot this page
    shot = _snap(page, label, out_dir, timestamp, depth=depth)
    results.append(shot)

    # Admin View: navigate back to overview after screenshotting (it's a toggle)
    if is_admin_view:
        log.info("%s Admin View captured — returning to %s", "  " * depth, admin_return_url)
        try:
            _goto(page, base_url + admin_return_url)
        except Exception:
            pass
        return

    if shot.get("error"):
        return

    # Ask Claude: what sub-sections and drillable lists are on this page?
    log.info("%s Asking Claude to analyze %s...", "  " * depth, label)
    analysis = _ask_claude_for_sub_nav(
        shot["screenshot_path"], page.url, label
    )

    # ── Sub-navigation items ───────────────────────────────────────────────
    for sub in analysis.get("sub_nav", []):
        _explore_section(
            page, ctx, sub, base_url, out_dir, timestamp,
            results, visited_urls, depth=depth + 1, max_depth=max_depth,
        )

    # ── Drillable list rows (devices, alerts, etc.) ────────────────────────
    drill_info = analysis.get("drillable_list", {})
    if drill_info and depth < max_depth:
        _drill_into_list(
            page, label, drill_info, base_url, out_dir, timestamp,
            results, visited_urls, depth=depth + 1,
        )


def _drill_into_list(page, parent_label: str, drill_info: dict,
                     base_url: str, out_dir: Path, timestamp: str,
                     results: list, visited_urls: set, depth: int):
    """
    Click into each row of a device/alert/fabric list and screenshot it.
    Follows pagination (next-page button) until all pages are exhausted.
    """
    row_selector = drill_info.get("row_selector", "")
    max_rows = drill_info.get("max_rows", 30)
    list_label = drill_info.get("list_label", "items")

    if not row_selector:
        return

    log.info("%s Drilling into %s list (up to %d items/page)...",
             "  " * depth, list_label, max_rows)

    max_pages = 10  # safety ceiling on pagination

    for page_num in range(max_pages):
        current_url = page.url

        try:
            rows = page.query_selector_all(row_selector)
            log.info("%s Page %d: found %d rows", "  " * depth, page_num + 1, len(rows))
        except Exception as e:
            log.warning("Could not query rows: %s", e)
            break

        if not rows:
            break

        for i, row in enumerate(rows[:max_rows]):
            try:
                row_text = row.inner_text()[:60].strip().replace("\n", " | ")
                pg_tag = f"p{page_num + 1}/" if page_num > 0 else ""
                item_label = f"{parent_label} › {list_label}[{pg_tag}{i+1}]: {row_text}"

                row.click()
                _wait(page)

                new_url = page.url
                if new_url in visited_urls or new_url == current_url:
                    page.go_back()
                    _wait(page)
                    continue

                visited_urls.add(new_url)
                shot = _snap(page, item_label, out_dir, timestamp, depth=depth)
                results.append(shot)

                log.info("%s   [p%d row%d] %s", "  " * depth,
                         page_num + 1, i + 1, row_text[:40])

                page.go_back()
                _wait(page)

            except Exception as e:
                log.warning("%s   Row %d failed: %s", "  " * depth, i, e)
                try:
                    _goto(page, current_url)
                except Exception:
                    pass

        # Try to advance to the next page
        if not _try_next_page(page):
            break
        log.info("%s Moving to page %d...", "  " * depth, page_num + 2)


# Common next-page button selectors (Ant Design and generic patterns)
_PAGINATION_NEXT_SELECTORS = [
    "li.ant-pagination-next:not(.ant-pagination-disabled) button",
    "li.ant-pagination-next:not(.ant-pagination-disabled)",
    "button[aria-label='Next page']:not([disabled])",
    "button[aria-label='next']:not([disabled])",
    "[class*='pagination'] [class*='next']:not([disabled]):not([class*='disabled'])",
    "[class*='pagination-next']:not([disabled]):not([class*='disabled'])",
    "a[rel='next']",
]


def _try_next_page(page) -> bool:
    """
    Attempt to click a 'next page' pagination button.
    Returns True if a next button was found and clicked.
    """
    for sel in _PAGINATION_NEXT_SELECTORS:
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible() and btn.is_enabled():
                btn.click()
                _wait(page)
                return True
        except Exception:
            continue
    return False


# ─── Claude nav decisions ─────────────────────────────────────────────────────

def _ask_claude_for_nav(screenshot_path: str, current_url: str) -> list[dict]:
    """
    After login, ask Claude to identify the top-level sidebar navigation items.
    Returns list of {label, url, selector}
    """
    api_key = _get_api_key()
    if not api_key:
        return _default_nav()

    prompt = f"""Look at this screenshot of a network management dashboard (Aviz Networks ONES platform).
Current URL: {current_url}

Identify all top-level navigation items visible in the LEFT SIDEBAR.
For each item, provide the URL path it would navigate to (based on the label and URL patterns you can infer).

Return ONLY valid JSON in this exact format (no markdown, no explanation):
{{
  "nav_items": [
    {{"label": "Overview", "url": "/overview"}},
    {{"label": "Monitor", "url": "/monitor"}},
    {{"label": "Analyze", "url": "/analyze"}},
    {{"label": "Manage", "url": "/manage"}},
    {{"label": "Configuration", "url": "/configuration"}},
    {{"label": "Settings", "url": "/settings"}}
  ]
}}

Base your answer on what you actually see in the sidebar."""

    raw = _call_claude_vision(screenshot_path, prompt)
    return _parse_json_nav(raw, key="nav_items")


def _ask_claude_for_sub_nav(screenshot_path: str, current_url: str,
                             page_label: str) -> dict:
    """
    After navigating to a page, ask Claude:
    1. What sub-navigation items exist?
    2. Is there a drillable list of devices/alerts/items?

    Returns {sub_nav: [...], drillable_list: {...}}
    """
    api_key = _get_api_key()
    if not api_key:
        return {"sub_nav": [], "drillable_list": {}}

    prompt = f"""You are analyzing a screenshot of the page: "{page_label}"
URL: {current_url}

Read the screenshot file at: {screenshot_path}

Answer THREE things:

1. SIDEBAR SUB-NAVIGATION: Are there sub-menu items visible in the LEFT SIDEBAR under the current section?
   (e.g. if we're in "Monitor", are Health, Topology, Protocols, Traffic, etc. listed below it in the sidebar?)
   Provide URL paths for each. Only include items NOT already open/active.

2. HORIZONTAL TABS: Are there tab buttons, pill buttons, or horizontal category switchers WITHIN the page content?
   (e.g. a Protocols page may have tabs: BGP | LACP | MCLAG | QoS | OSPF | ISIS)
   (e.g. a Components page may have tabs: PSU | Fans | Transceivers | Temperature)
   For tabs that change the URL, provide the URL. For tabs that just switch the view (no URL change), leave url empty and provide a CSS selector to click.
   IMPORTANT: list ALL visible tabs, not just the first one.

3. DRILLABLE_LIST: Is there a table or list of items on this page that a user would click into for details?
   (e.g. a table of devices, alerts, fabrics, BGP neighbors — clicking a row opens a detail page)
   If yes, what CSS selector would select the clickable rows?
   Common selectors: "tbody tr", "table tr[class*='row']", "[class*='device-row']", "tr.cursor-pointer"

Return ONLY valid JSON (no markdown, no explanation):
{{
  "sub_nav": [
    {{"label": "Health", "url": "/monitor/health"}},
    {{"label": "Protocols", "url": "/monitor/protocols"}}
  ],
  "tabs": [
    {{"label": "BGP",   "url": "/monitor/protocols/bgp"}},
    {{"label": "LACP",  "url": "",  "selector": "button[role='tab']:has-text('LACP')"}},
    {{"label": "MCLAG", "url": "",  "selector": "button[role='tab']:has-text('MCLAG')"}},
    {{"label": "QoS",   "url": "",  "selector": "button[role='tab']:has-text('QoS')"}}
  ],
  "drillable_list": {{
    "list_label": "BGP neighbors",
    "row_selector": "tbody tr",
    "max_rows": 20
  }}
}}

Rules:
- "sub_nav": sidebar links only. Empty array if none.
- "sub_nav": sidebar links only. Empty array if none.
- "tabs": horizontal tab/pill buttons that switch between CONTENT SECTIONS (e.g. BGP | LACP | MCLAG | QoS | PSU | Fans). Empty array if none. List EVERY tab you see.
- DO NOT include time-range filter buttons (Live, 1h, 2h, 4h, 12h, 1d, 1w, 2w, etc.) in tabs — these are chart filters, not navigation.
- DO NOT include status filter buttons (UP, Down, All, Active, Inactive, etc.) in tabs — these are table filters, not navigation.
- "drillable_list": only if clicking a row navigates to a detail page. Empty object {{}} if none.
- For tabs: if the tab changes the URL, fill "url". If it's a client-side switch, leave "url" as "" and fill "selector".
- Base your answer ONLY on what you actually see in the screenshot."""

    raw = _call_claude_vision(screenshot_path, prompt)
    return _parse_json_subnav(raw)


def _call_claude_vision(screenshot_path: str, prompt: str) -> str:
    """Call Claude API with a screenshot image for vision analysis."""
    api_key = _get_api_key()
    if not api_key:
        log.warning("No ANTHROPIC_API_KEY — cannot call Claude vision")
        return ""

    path = Path(screenshot_path)
    if not path.exists():
        log.warning("Screenshot not found: %s", path)
        return ""

    try:
        img_b64 = base64.standard_b64encode(path.read_bytes()).decode()
    except Exception as e:
        log.warning("Could not read screenshot %s: %s", screenshot_path, e)
        return ""

    client = anthropic.Anthropic(api_key=api_key)
    try:
        response = client.messages.create(
            model=NAV_MODEL,
            max_tokens=NAV_MAX_TOKENS,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": img_b64,
                        },
                    },
                    {
                        "type": "text",
                        "text": prompt,
                    },
                ],
            }],
        )
        return response.content[0].text.strip()
    except anthropic.APIStatusError as e:
        log.warning("Claude API error %s: %s", e.status_code, e.message)
        return ""
    except Exception as e:
        log.warning("Claude vision call failed: %s", e)
        return ""


# ─── JSON parsers ─────────────────────────────────────────────────────────────

def _parse_json_nav(raw: str, key: str) -> list[dict]:
    try:
        # Strip markdown code fences if present
        raw = re.sub(r"```json\s*|\s*```", "", raw).strip()
        data = json.loads(raw)
        items = data.get(key, [])
        return [i for i in items if i.get("label") and i.get("url")]
    except Exception as e:
        log.warning("Failed to parse Claude nav JSON: %s\nRaw: %s", e, raw[:200])
        return _default_nav()


def _parse_json_subnav(raw: str) -> dict:
    try:
        raw = re.sub(r"```json\s*|\s*```", "", raw).strip()
        data = json.loads(raw)
        sidebar = data.get("sub_nav", [])
        tabs = data.get("tabs", [])
        # Merge tabs into sub_nav — tabs use selector when url is absent
        combined = list(sidebar)
        for tab in tabs:
            if tab.get("label"):
                combined.append(tab)
        return {
            "sub_nav": combined,
            "drillable_list": data.get("drillable_list", {}),
        }
    except Exception as e:
        log.warning("Failed to parse Claude subnav JSON: %s\nRaw: %s", e, raw[:200])
        return {"sub_nav": [], "drillable_list": {}}


def _default_nav() -> list[dict]:
    """Fallback nav if Claude is unavailable."""
    return [
        {"label": "Overview",       "url": "/overview"},
        {"label": "Monitor",        "url": "/monitor/health"},
        {"label": "Analyze",        "url": "/analyze/hardware"},
        {"label": "Manage",         "url": "/manage/devices"},
        {"label": "Configuration",  "url": "/configuration/configure"},
        {"label": "Settings",       "url": "/settings"},
    ]


# ─── Playwright helpers ────────────────────────────────────────────────────────

def _snap(page, label: str, out_dir: Path, timestamp: str,
          depth: int = 0) -> dict:
    safe = re.sub(r"[^\w\-]", "_", label)[:60]
    path = str(out_dir / f"{timestamp}_d{depth}_{safe}.png")
    result = {"label": label, "url": page.url,
               "screenshot_path": path, "depth": depth, "error": None}
    try:
        page.screenshot(path=path, full_page=True)
    except Exception as e:
        result["error"] = str(e)
        log.warning("Screenshot failed for %s: %s", label, e)
    return result


def _goto(page, url: str):
    try:
        page.goto(url, wait_until="networkidle", timeout=25_000)
    except PWTimeout:
        pass  # partial load is fine — screenshot whatever rendered


def _wait(page, ms: int = 2000):
    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except PWTimeout:
        pass
    page.wait_for_timeout(ms)


def _click_selector(page, selector: str):
    page.click(selector, timeout=1_500)
    _wait(page)


def _login(page, username: str, password: str):
    try:
        page.wait_for_selector("input[name='username']", timeout=8_000)
    except PWTimeout:
        return

    page.fill("input[name='username']", username)
    page.fill("input[type='password']", password)
    page.click("button[type='submit']")

    try:
        page.wait_for_url(lambda u: "/login" not in u, timeout=15_000)
    except PWTimeout:
        pass
    _wait(page)

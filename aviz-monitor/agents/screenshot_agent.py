"""
Screenshot Agent
-----------------
Uses Playwright to:
  1. Log in to the Aviz Networks dashboard.
  2. Auto-discover all sidebar navigation links.
  3. Screenshot every discovered page.
  4. Return a list of {label, path, screenshot_path} dicts.
"""

import os
import time
import logging
from pathlib import Path
from datetime import datetime

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

log = logging.getLogger(__name__)


def capture_all_pages(config) -> list[dict]:
    """
    Log in and screenshot every page.

    Returns:
        List of dicts:
          {
            "label":           str,   # human-readable page name
            "path":            str,   # URL path e.g. "/overview"
            "screenshot_path": str,   # absolute file path to PNG
            "error":           str | None
          }
    """
    base_url = config.APP_URL.rstrip("/")
    out_dir = Path(config.SCREENSHOT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=config.HEADLESS_BROWSER)
        context = browser.new_context(
            viewport={"width": 1600, "height": 900},
            ignore_https_errors=True,
        )
        page = context.new_page()

        # ── 1. Login ──────────────────────────────────────────────────────────
        log.info("Logging in to %s", base_url)
        try:
            page.goto(base_url, wait_until="networkidle", timeout=30_000)
        except Exception:
            page.goto(base_url, timeout=30_000)

        # Handle common login form patterns
        _do_login(page, config.APP_USERNAME, config.APP_PASSWORD)
        log.info("Login complete, current URL: %s", page.url)

        # ── 2. Discover sidebar links ─────────────────────────────────────────
        discovered = _discover_nav_links(page, base_url)
        # Merge with explicit PAGES from config (config wins on label)
        page_map = {}
        for path, label in config.PAGES.items():
            page_map[path] = label
        for path, label in discovered.items():
            if path not in page_map:
                page_map[path] = label

        log.info("Pages to screenshot: %s", list(page_map.keys()))

        # ── 3. Screenshot each page ───────────────────────────────────────────
        for path, label in page_map.items():
            url = base_url + path
            safe_name = path.strip("/").replace("/", "_") or "home"
            out_path = str(out_dir / f"{timestamp}_{safe_name}.png")

            result = {"label": label, "path": path, "screenshot_path": out_path, "error": None}
            try:
                log.info("Capturing %s → %s", label, url)
                page.goto(url, wait_until="networkidle", timeout=20_000)
                # Extra wait for JS-heavy dashboards to fully render
                page.wait_for_timeout(2500)
                page.screenshot(path=out_path, full_page=True)
                log.info("  Saved: %s", out_path)
            except PWTimeout:
                log.warning("  Timeout on %s, taking partial screenshot", url)
                try:
                    page.screenshot(path=out_path, full_page=True)
                except Exception as e:
                    result["error"] = f"Timeout + screenshot failed: {e}"
            except Exception as e:
                log.error("  Failed %s: %s", url, e)
                result["error"] = str(e)

            results.append(result)

        browser.close()

    return results


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _do_login(page, username: str, password: str):
    """
    Attempt to fill and submit a login form.
    Handles the most common patterns (username/email + password fields).
    """
    # Wait for a form field to appear
    for selector in ["input[type='text']", "input[name='username']",
                     "input[name='email']", "input[id*='user']", "input[id*='email']"]:
        try:
            page.wait_for_selector(selector, timeout=5_000)
            break
        except PWTimeout:
            continue

    # Fill username
    for sel in ["input[name='username']", "input[name='email']",
                "input[type='text']", "input[id*='user']"]:
        try:
            page.fill(sel, username)
            break
        except Exception:
            continue

    # Fill password
    for sel in ["input[name='password']", "input[type='password']"]:
        try:
            page.fill(sel, password)
            break
        except Exception:
            continue

    # Submit
    for sel in ["button[type='submit']", "input[type='submit']",
                "button:has-text('Login')", "button:has-text('Sign in')",
                "button:has-text('Log in')"]:
        try:
            page.click(sel)
            break
        except Exception:
            continue

    # Wait for redirect away from login page
    try:
        page.wait_for_url(lambda url: "/login" not in url, timeout=15_000)
    except PWTimeout:
        pass

    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except PWTimeout:
        pass


def _discover_nav_links(page, base_url: str) -> dict[str, str]:
    """
    Parse sidebar / nav links from the current page.
    Returns {path: label} dict.
    """
    discovered = {}
    try:
        # Common sidebar selectors for React/Angular dashboards
        selectors = [
            "nav a",
            "aside a",
            "[class*='sidebar'] a",
            "[class*='nav'] a",
            "[class*='menu'] a",
            "[role='navigation'] a",
        ]
        links = []
        for sel in selectors:
            links = page.query_selector_all(sel)
            if links:
                break

        for link in links:
            href = link.get_attribute("href") or ""
            text = (link.inner_text() or "").strip()
            if not text or not href:
                continue
            # Keep only internal paths
            if href.startswith("http") and base_url not in href:
                continue
            path = href.replace(base_url, "").strip() or "/"
            if path and path != "#" and not path.startswith("javascript"):
                discovered[path] = text

        log.info("Auto-discovered %d nav links", len(discovered))
    except Exception as e:
        log.warning("Nav discovery failed: %s", e)

    return discovered

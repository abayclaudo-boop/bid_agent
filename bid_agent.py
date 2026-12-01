#!/usr/bin/env python3
"""
Bid News Agent
==============
A scheduled Python agent that:
  1. Fetches a configurable news/tender listing page.
  2. Extracts candidate bid items (title + URL).
  3. Asks GLM (via `z-ai` CLI) to judge relevance, categorize,
     and produce a 2-line summary.
  4. Sends rich Telegram notifications (with inline "View original"
     button) for each newly-discovered relevant bid.
  5. Persists every sent item in SQLite to prevent duplicate alerts.

Usage:
    python bid_agent.py            # Run one cycle, then exit.
    python bid_agent.py --daemon   # Run forever on a fixed interval.
    python bid_agent.py --dry-run  # Fetch + filter, but do NOT send
                                    # Telegram messages. Good for testing.
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv


# ---------------------------------------------------------------------------
# Constants & paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.yaml")
ENV_PATH = os.path.join(SCRIPT_DIR, ".env")


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------
def _find_data_page(html_src: str) -> str | None:
    """Return the Inertia page JSON text (already decoded), or None.

    Supports both layouts:
      1. NEW: <script data-page="app" type="application/json">{...}</script>
      2. OLD: <div id="app" data-page="{&quot;...&quot;}"> (any attribute
         order, single or double quotes, extra attributes)
    """
    src = html_src or ""
    # NEW layout: JSON is the body of a <script> tag carrying data-page
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", src, re.DOTALL | re.IGNORECASE):
        if re.search(r"\bdata-page\b", m.group(1), re.IGNORECASE):
            body = m.group(2).strip()
            if body.startswith("{"):
                return body
    # OLD layout: JSON is HTML-escaped inside the attribute value
    for tag in re.finditer(r"<(?:div|script)\b[^>]*>", src, re.IGNORECASE):
        m = re.search(r"""\bdata-page\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag.group(0), re.DOTALL)
        if m:
            val = m.group(1) if m.group(1) is not None else m.group(2)
            if val.lstrip().startswith(("{", "&#123;", "&lbrace;")):
                return html.unescape(val)
    return None


def _snippets(text: str) -> str:
    """Safe extra context: captcha vendor mentions, script hosts, visible text."""
    try:
        low = text.lower()
        ctx = []
        for kw in ("captcha", "turnstile", "challenge", "cf-"):
            i = low.find(kw)
            if i >= 0:
                ctx.append("%s@%d: %r" % (kw, i, re.sub(r"\s+", " ", text[max(0, i-80):i+120])))
        srcs = re.findall(r"<script[^>]+src=[\"']([^\"']+)", text, re.I)[:8]
        vis = re.sub(r"<(script|style)\b.*?</\1>", " ", text, flags=re.S | re.I)
        vis = re.sub(r"<[^>]+>", " ", vis)
        vis = re.sub(r"\s+", " ", html.unescape(vis)).strip()[:300]
        return "ctx=%s scripts=%s visible_text=%r | " % (ctx[:2], srcs, vis)
    except Exception:
        return ""


def _describe_response(resp) -> str:
    """One safe line describing what a site returned (no cookies/body dump)."""
    try:
        text = resp.text or ""
        title = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        title = html.unescape(title.group(1).strip())[:80] if title else "-"
        low = text.lower()
        hints = [h for h in ("just a moment", "cloudflare", "cf-chl", "captcha",
                             "access denied", "attention required", "enable javascript",
                             "bot", "forbidden") if h in low]
        return _snippets(text) + ("status=%s size=%d title=%r server=%s final_url=%s hints=%s has_data_page=%s"
                % (resp.status_code, len(text), title,
                   resp.headers.get("server", "-"), resp.url, hints or "none",
                   _find_data_page(text) is not None))
    except Exception as exc:  # never let diagnostics break the run
        return "could not describe response: %s" % exc


@dataclass
class BidItem:
    """A single candidate item pulled from the listing page."""
    site_name: str
    source_url: str          # Absolute URL of the bid detail page
    title: str               # Best-effort title text
    raw_html: str = ""       # Optional HTML snippet for richer LLM context
    # Optional structured metadata (filled when the source exposes JSON)
    item_id: str = ""        # Site-native tender ID (used as dedupe key alongside URL)
    company_name: str = ""   # Issuing organization
    deadline: str = ""       # Bid closing date (text or ISO)
    deadline_iso: str = ""   # Raw ISO datetime if available
    opening_date: str = ""   # Bid opening date (text or ISO)
    published_at: str = ""   # Publish date if known
    region: str = ""         # Region if known
    source_name: str = ""     # Publication source (e.g. "Addis Zemen")
    bid_doc_price: str = ""  # Cost to obtain tender documents
    bid_bond: str = ""       # Required bid bond / security
    category_hint: str = ""  # Source-side category hint (LLM may override)
    found_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )


@dataclass
class LLMJudgment:
    """Structured response returned by the GLM filter."""
    is_relevant: bool
    relevance_score: int
    category: str
    deadline: str
    budget: str
    summary: str
    raw: str = ""


class RateLimitError(Exception):
    """Raised when the z-ai API returns HTTP 429."""


class _GroqModelNotFoundError(Exception):
    """Internal: raised when Groq returns 404 for a model name, so
    _call_groq can try the next model in the fallback chain."""


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def setup_logging(log_path: str, level: str = "INFO") -> logging.Logger:
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    logger = logging.getLogger("bid_agent")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Prevent duplicate handlers when reloaded
    if logger.handlers:
        return logger
    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------
def load_config() -> dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    # Resolve relative paths against SCRIPT_DIR so the agent is portable
    # across GitHub Actions, PythonAnywhere, VPS, and local dev — no
    # need to edit config.yaml when moving between environments.
    for key in ("db_path", "log_file"):
        v = cfg.get(key)
        if v and not os.path.isabs(v):
            cfg[key] = os.path.join(SCRIPT_DIR, v)
    return cfg


# ---------------------------------------------------------------------------
# Login authenticator
# ---------------------------------------------------------------------------
class LoginAuthenticator:
    """Performs a Laravel/Inertia-style form login and returns an
    authenticated `requests.Session` that can be reused for listing
    fetches. Reads credentials from environment variables.
    """

    def __init__(
        self,
        login_cfg: dict[str, Any],
        user_agent: str,
        logger: logging.Logger,
        email_env_var: str = "SITE_LOGIN_EMAIL",
        password_env_var: str = "SITE_LOGIN_PASSWORD",
    ) -> None:
        self.cfg = login_cfg
        self.user_agent = user_agent
        self.logger = logger
        self.email_env_var = email_env_var
        self.password_env_var = password_env_var

    def login(self) -> requests.Session | None:
        email = os.environ.get(self.email_env_var, "").strip()
        password = os.environ.get(self.password_env_var, "").strip()
        if not email or not password:
            self.logger.warning(
                "Login skipped — %s / %s not set in environment.",
                self.email_env_var, self.password_env_var,
            )
            return None

        url = self.cfg.get("url", "")
        action_url = self.cfg.get("action_url", url)
        email_field = self.cfg.get("email_field", "email")
        password_field = self.cfg.get("password_field", "password")
        csrf_field = self.cfg.get("csrf_field", "_token")

        session = requests.Session()
        session.headers.update({
            "User-Agent": self.user_agent,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })

        # Step 1: GET the login page to obtain cookies + CSRF token
        try:
            self.logger.info("Login step 1: GET %s", url)
            resp = session.get(url, timeout=30)
            resp.raise_for_status()
        except Exception as exc:
            self.logger.error("Login GET failed: %s", exc)
            return None

        csrf_token = self._extract_csrf(resp.text)
        if not csrf_token:
            self.logger.error(
                "Could not extract CSRF token from login page. Aborting login."
            )
            self.logger.error("Login page diagnostics: %s", _describe_response(resp))
            return None
        self.logger.info("Login step 1 OK — CSRF token: %s…", csrf_token[:12])

        # Step 2: POST credentials
        body = {
            email_field: email,
            password_field: password,
            csrf_field: csrf_token,
        }
        # Detect any extra static fields the site may require
        for k, v in (self.cfg.get("extra_fields") or {}).items():
            body[k] = v

        try:
            self.logger.info("Login step 2: POST %s", action_url)
            post_resp = session.post(
                action_url,
                data=body,
                timeout=30,
                allow_redirects=True,
                headers={"Referer": url},
            )
        except Exception as exc:
            self.logger.error("Login POST failed: %s", exc)
            return None

        # Laravel returns 302 redirect on success; 422 on validation error;
        # 200 with the login form re-rendered (with `errors` populated) on
        # failed credentials.
        if post_resp.status_code in (200, 302) and "/login" not in post_resp.url:
            self.logger.info(
                "Login OK (final URL: %s, status=%d)",
                post_resp.url, post_resp.status_code,
            )
            return session
        # Fallback heuristic: did the response set an `auth.user` cookie?
        # Inspect the resulting page props for an authenticated user.
        if self._looks_authenticated(post_resp.text):
            self.logger.info("Login OK (auth.user present in subsequent page)")
            return session
        self.logger.error(
            "Login likely FAILED — final URL: %s, status=%d. "
            "Check credentials.",
            post_resp.url, post_resp.status_code,
        )
        return None

    def _extract_csrf(self, html_src: str) -> str | None:
        """Pull the CSRF token out of a Laravel/Inertia page."""
        # Inertia.js: token is in the `data-page` JSON on <div id="app">
        m = _find_data_page(html_src)
        if m:
            try:
                page_data = json.loads(m)
                token = (page_data.get("props") or {}).get("csrf_token")
                if token:
                    return token
            except json.JSONDecodeError:
                pass
        # Standard Laravel: <meta name="csrf-token" content="...">
        m = re.search(
            r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)',
            html_src,
        )
        if m:
            return m.group(1)
        # Fallback: hidden form input
        m = re.search(
            r'<input[^>]+name=["\']_token["\'][^>]+value=["\']([^"\']+)',
            html_src,
        )
        if m:
            return m.group(1)
        return None

    @staticmethod
    def _looks_authenticated(html_src: str) -> bool:
        """Heuristic: an Inertia.js page that reports `auth.user` populated."""
        m = _find_data_page(html_src)
        if not m:
            return False
        try:
            page_data = json.loads(m)
        except json.JSONDecodeError:
            return False
        auth = (page_data.get("props") or {}).get("auth") or {}
        user = auth.get("user")
        return bool(user)


# ---------------------------------------------------------------------------
# SQLite dedupe store
# ---------------------------------------------------------------------------
class SentStore:
    """SQLite-backed store of item URLs already sent to Telegram."""

    def __init__(self, db_path: str, logger: logging.Logger) -> None:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_items (
                url         TEXT PRIMARY KEY,
                title       TEXT NOT NULL,
                category    TEXT,
                sent_at     TEXT NOT NULL,
                source_site TEXT
            )
            """
        )
        self.conn.commit()
        self.logger = logger

    def already_sent(self, url: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM sent_items WHERE url = ?", (url,)
        )
        return cur.fetchone() is not None

    def mark_sent(
        self,
        url: str,
        title: str,
        category: str,
        source_site: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO sent_items (url, title, category, sent_at, source_site)
            VALUES (?, ?, ?, ?, ?)
            """,
            (url, title, category, datetime.now(timezone.utc).isoformat(), source_site),
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------------------
# Dashboard writer (publishes sent tenders to a static web page)
# ---------------------------------------------------------------------------
class DashboardWriter:
    """Appends each sent tender to data/tenders.jsonl and regenerates
    data/index.html — a mobile-friendly static dashboard that mirrors
    what was sent to Telegram. The workflow deploys this to GitHub
    Pages so the user has a public web URL with the same alerts.
    """

    def __init__(self, jsonl_path: str, html_path: str, logger: logging.Logger) -> None:
        self.jsonl_path = jsonl_path
        self.html_path = html_path
        # Plain JSON array file (easier for Windows / mobile apps to
        # consume via a single HTTP GET + deserialize). Same data as
        # the JSONL, just formatted as a single JSON array.
        self.json_path = os.path.join(os.path.dirname(jsonl_path), "tenders.json")
        self.logger = logger
        os.makedirs(os.path.dirname(jsonl_path), exist_ok=True)
        os.makedirs(os.path.dirname(html_path), exist_ok=True)

    def append_tender(
        self,
        item: "BidItem",
        judgment: "LLMJudgment",
    ) -> None:
        """Append one sent tender to the JSONL log. Skips if URL already
        present (idempotent — safe to call multiple times for the same item)."""
        # Read existing entries to check for duplicates
        existing_urls: set[str] = set()
        try:
            with open(self.jsonl_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if "source_url" in entry:
                            existing_urls.add(entry["source_url"])
                    except json.JSONDecodeError:
                        continue
        except FileNotFoundError:
            pass

        if item.source_url in existing_urls:
            return  # Already in dashboard — don't duplicate

        entry = {
            "title": item.title,
            "category": judgment.category,
            "company_name": item.company_name,
            "deadline": item.deadline,
            "opening_date": item.opening_date,
            "published_at": item.published_at,
            "source_name": item.source_name,
            "bid_doc_price": item.bid_doc_price,
            "bid_bond": item.bid_bond,
            "region": item.region,
            "budget": judgment.budget,
            "summary": judgment.summary,
            "relevance_score": judgment.relevance_score,
            "source_url": item.source_url,
            "site_name": item.site_name,
            "found_at": item.found_at,
        }
        with open(self.jsonl_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.logger.info("Dashboard: appended tender %s", item.source_url[-12:])

    def regenerate_html(self, site_name: str = "Bid News Agent") -> None:
        """Read all tenders from the JSONL file and write:
          - data/index.html  (mobile-friendly static dashboard)
          - data/tenders.json (plain JSON array — for Windows / mobile app consumption)
        """
        tenders: list[dict] = []
        try:
            with open(self.jsonl_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        tenders.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except FileNotFoundError:
            pass

        # Newest first
        tenders.sort(key=lambda t: t.get("found_at", ""), reverse=True)

        html = self._render_html(tenders, site_name)
        with open(self.html_path, "w", encoding="utf-8") as f:
            f.write(html)
        self.logger.info(
            "Dashboard: regenerated HTML with %d tenders at %s",
            len(tenders), self.html_path,
        )

        # Plain JSON array file — one-shot GET + deserialize for apps.
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(tenders, f, ensure_ascii=False, indent=2)
        self.logger.info(
            "Dashboard: wrote JSON array with %d tenders at %s",
            len(tenders), self.json_path,
        )

    def _render_html(self, tenders: list[dict], site_name: str) -> str:
        """Build the full HTML document."""
        from html import escape as htmlescape

        cards_html: list[str] = []
        for t in tenders:
            title = htmlescape(t.get("title", "(no title)"))
            category = htmlescape(t.get("category", "Other"))
            company = htmlescape(t.get("company_name") or "—")
            deadline = htmlescape(t.get("deadline") or "—")
            opening = htmlescape(t.get("opening_date") or "—")
            published = htmlescape(t.get("published_at") or "—")
            source = htmlescape(t.get("source_name") or "—")
            doc_price = htmlescape(t.get("bid_doc_price") or "—")
            bid_bond = htmlescape(t.get("bid_bond") or "—")
            region = htmlescape(t.get("region") or "—")
            budget = htmlescape(t.get("budget") or "—")
            summary = htmlescape(t.get("summary") or "(no summary)")
            url = htmlescape(t.get("source_url", "#"), quote=True)
            found = htmlescape(t.get("found_at", ""))
            score = t.get("relevance_score", 0)

            cards_html.append(f"""
        <article class="card">
          <header>
            <span class="category">{category}</span>
            <span class="score">Relevance: {score}</span>
          </header>
          <h2>{title}</h2>
          <div class="meta">
            <div><span>🏢 Organization</span><strong>{company}</strong></div>
            <div><span>📅 Bid closing</span><strong>{deadline}</strong></div>
            <div><span>🔓 Bid opening</span><strong>{opening}</strong></div>
            <div><span>📰 Published</span><strong>{published}</strong></div>
            <div><span>📊 Source</span><strong>{source}</strong></div>
            <div><span>💵 Doc price</span><strong>{doc_price}</strong></div>
            <div><span>🔒 Bid bond</span><strong>{bid_bond}</strong></div>
            <div><span>🌐 Region</span><strong>{region}</strong></div>
            <div><span>💰 Budget</span><strong>{budget}</strong></div>
          </div>
          <div class="summary">
            <h3>📋 Summary</h3>
            <p>{summary}</p>
          </div>
          <a class="view-btn" href="{url}" target="_blank" rel="noopener">
            🔗 View original tender
          </a>
          <footer>Spotted: {found}</footer>
        </article>
""")

        cards_block = "\n".join(cards_html) if cards_html else """
        <div class="empty">
          <h2>No tenders yet</h2>
          <p>The agent hasn't sent any alerts. Trigger a manual run in the Actions tab to populate this page.</p>
        </div>
"""

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{htmlescape(site_name)} — Vehicle Tender Dashboard</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
      background: #f5f7fa; color: #1a202c; line-height: 1.6;
      padding: 20px;
    }}
    .container {{ max-width: 900px; margin: 0 auto; }}
    header.page-header {{
      text-align: center; margin-bottom: 30px; padding-bottom: 20px;
      border-bottom: 2px solid #e2e8f0;
    }}
    header.page-header h1 {{ color: #2c5282; font-size: 1.8rem; }}
    header.page-header p {{ color: #718096; margin-top: 5px; font-size: 0.95rem; }}
    .card {{
      background: white; border-radius: 12px; padding: 20px;
      margin-bottom: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.06);
      border-left: 4px solid #4299e1;
    }}
    .card header {{
      display: flex; justify-content: space-between; align-items: center;
      margin-bottom: 12px; font-size: 0.85rem;
    }}
    .category {{
      background: #ebf8ff; color: #2b6cb0; padding: 4px 10px;
      border-radius: 12px; font-weight: 600;
    }}
    .score {{ color: #718096; }}
    .card h2 {{ font-size: 1.15rem; color: #1a202c; margin-bottom: 15px; line-height: 1.4; }}
    .meta {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px 20px; margin-bottom: 15px; font-size: 0.9rem; }}
    .meta div {{ display: flex; flex-direction: column; }}
    .meta span {{ color: #718096; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.5px; }}
    .meta strong {{ color: #2d3748; font-weight: 500; }}
    .summary {{ background: #f7fafc; padding: 12px; border-radius: 8px; margin-bottom: 15px; }}
    .summary h3 {{ font-size: 0.85rem; color: #4a5568; margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.5px; }}
    .summary p {{ font-size: 0.92rem; color: #2d3748; }}
    .view-btn {{
      display: inline-block; background: #4299e1; color: white !important;
      padding: 10px 18px; border-radius: 8px; text-decoration: none;
      font-weight: 600; font-size: 0.92rem; transition: background 0.2s;
    }}
    .view-btn:hover {{ background: #3182ce; }}
    .card footer {{ margin-top: 12px; font-size: 0.75rem; color: #a0aec0; text-align: right; }}
    .empty {{ text-align: center; padding: 60px 20px; color: #718096; }}
    .empty h2 {{ margin-bottom: 10px; color: #4a5568; }}
    @media (max-width: 600px) {{
      .meta {{ grid-template-columns: 1fr; }}
      .card h2 {{ font-size: 1.05rem; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header class="page-header">
      <h1>🚗 {htmlescape(site_name)}</h1>
      <p>Vehicle garage maintenance + vehicle purchase tenders from 2merkato</p>
    </header>
    {cards_block}
  </div>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------
class SiteScraper:
    """Fetches a listing page and extracts candidate bid items.

    Supports two parsing modes (selectable via site config):
      - `parser: html`        (default) — CSS selectors over rendered HTML.
      - `parser: inertia_json`           — extract JSON from
        `<div id="app" data-page="...">` (Laravel/Inertia.js SPAs).
    """

    def __init__(
        self,
        site_cfg: dict[str, Any],
        user_agent: str,
        logger: logging.Logger,
        session: requests.Session | None = None,
    ) -> None:
        self.cfg = site_cfg
        self.user_agent = user_agent
        self.logger = logger
        self.session = session  # If provided, use for cookie persistence
        self.name = site_cfg.get("name", site_cfg.get("url", "site"))
        self.url = site_cfg["url"]
        self.use_browser = bool(site_cfg.get("use_browser", False))
        self.parser_mode = (site_cfg.get("parser") or "html").lower()

    # ---- Public entry ----------------------------------------------------
    def fetch_items(self) -> list[BidItem]:
        """Return the list of candidate items on the listing page."""
        html = self._fetch_html()
        if not html:
            return []
        if self.parser_mode == "inertia_json":
            return self._parse_inertia_json(html)
        return self._parse_items(html)

    # ---- HTML acquisition -----------------------------------------------
    def _fetch_html(self) -> str:
        if self.use_browser:
            return self._fetch_via_browser()
        return self._fetch_via_requests()

    def _fetch_via_requests(self) -> str:
        try:
            headers = {
                "User-Agent": self.user_agent,
                "Accept-Language": "en-US,en;q=0.9",
            }
            if self.session:
                resp = self.session.get(self.url, headers=headers, timeout=30)
            else:
                resp = requests.get(self.url, headers=headers, timeout=30)
            resp.raise_for_status()
            return resp.text
        except Exception as exc:
            self.logger.error(
                "HTTP fetch failed for %s: %s", self.url, exc
            )
            return ""

    def _fetch_via_browser(self) -> str:
        """Use `agent-browser` CLI to render JS-heavy pages."""
        try:
            # open
            subprocess.run(
                ["agent-browser", "open", self.url],
                check=True, capture_output=True, timeout=60,
            )
            time.sleep(2)  # allow JS to populate
            # dump HTML via eval
            proc = subprocess.run(
                ["agent-browser", "eval", "document.documentElement.outerHTML"],
                capture_output=True, text=True, timeout=30,
            )
            if proc.returncode != 0:
                self.logger.error(
                    "agent-browser eval failed: %s", proc.stderr[:500]
                )
                return ""
            # The CLI prints JSON-ish output; strip wrapper if present.
            out = proc.stdout.strip()
            try:
                parsed = json.loads(out)
                if isinstance(parsed, dict) and "result" in parsed:
                    out = parsed["result"]
            except json.JSONDecodeError:
                pass
            return out
        except Exception as exc:
            self.logger.error("agent-browser fetch failed for %s: %s",
                              self.url, exc)
            return ""

    # ---- Inertia JSON parsing -------------------------------------------
    def _parse_inertia_json(self, html_src: str) -> list[BidItem]:
        """Parse a Laravel/Inertia SPA page that embeds tender data
        as JSON inside `<div id="app" data-page="...">`."""
        m = _find_data_page(html_src)
        if not m:
            self.logger.error(
                "[%s] inertia_json parser: no <div id='app' data-page='...'> "
                "found in HTML. Aborting.", self.name,
            )
            return []
        try:
            page_data = json.loads(m)
        except json.JSONDecodeError as exc:
            self.logger.error(
                "[%s] inertia_json parser: failed to decode data-page JSON: %s",
                self.name, exc,
            )
            return []

        # Walk the dotted path (default: props.tenders.data)
        path = self.cfg.get("json_path", "props.tenders.data")
        node: Any = page_data
        for seg in path.split("."):
            if isinstance(node, dict) and seg in node:
                node = node[seg]
            elif isinstance(node, list) and seg.isdigit():
                node = node[int(seg)]
            else:
                self.logger.error(
                    "[%s] inertia_json parser: path '%s' not found in data-page "
                    "(stopped at segment '%s').", self.name, path, seg,
                )
                return []
        if not isinstance(node, list):
            self.logger.error(
                "[%s] inertia_json parser: path '%s' did not resolve to a list.",
                self.name, path,
            )
            return []

        id_field = self.cfg.get("id_field", "id")
        title_field = self.cfg.get("title_field", "title")
        detail_template = self.cfg.get(
            "detail_url_template", self.url.rstrip("/") + "/{id}"
        )
        company_field = self.cfg.get("company_field", "company")
        deadline_field = self.cfg.get("deadline_field", "bid_closing_date_text")
        deadline_iso_field = self.cfg.get("deadline_iso_field", "bid_closing_date")
        opening_field = self.cfg.get("opening_date_field", "bid_opening_date_text")
        opening_iso_field = self.cfg.get("opening_date_iso_field", "bid_opening_date")
        published_field = self.cfg.get("published_at_field", "published_at")
        region_field = self.cfg.get("region_field", "region")
        sources_field = self.cfg.get("sources_field", "sources")
        bid_doc_price_field = self.cfg.get("bid_document_price_field", "bid_document_price")
        bid_bond_field = self.cfg.get("bid_bond_field", "bid_bond")

        def _pick_text(raw_item: dict, text_field: str, iso_field: str = "") -> str:
            """Prefer the human-readable text field; fall back to the ISO
            datetime field if the text is empty/null/None."""
            val = raw_item.get(text_field)
            if val and isinstance(val, str) and val.strip():
                return val.strip()
            if iso_field:
                iso = raw_item.get(iso_field)
                if iso and isinstance(iso, str) and iso.strip():
                    return iso.strip()
            return ""

        items: list[BidItem] = []
        for raw_item in node:
            if not isinstance(raw_item, dict):
                continue
            item_id = str(raw_item.get(id_field, "")).strip()
            title = str(raw_item.get(title_field, "")).strip()
            if not item_id or not title:
                continue
            detail_url = detail_template.format(id=item_id)

            # Company may be a nested dict with `name_en` / `name_am`
            company = raw_item.get(company_field)
            company_name = ""
            if isinstance(company, dict):
                company_name = (
                    company.get("name_en")
                    or company.get("name_am")
                    or company.get("name")
                    or ""
                )
            elif isinstance(company, str):
                company_name = company

            # Region may also be a nested dict
            region = raw_item.get(region_field)
            region_name = ""
            if isinstance(region, dict):
                region_name = (
                    region.get("name_en") or region.get("name") or ""
                )
            elif isinstance(region, str):
                region_name = region

            # Sources is a list of {name_en, name_am, publication_date}
            # Pick the first source's name_en as the publication source.
            source_name = ""
            sources_list = raw_item.get(sources_field) or []
            if isinstance(sources_list, list) and sources_list:
                first = sources_list[0]
                if isinstance(first, dict):
                    source_name = (
                        first.get("name_en")
                        or first.get("name_am")
                        or first.get("name")
                        or ""
                    )

            bid_doc_price = str(raw_item.get(bid_doc_price_field) or "").strip()
            bid_bond = str(raw_item.get(bid_bond_field) or "").strip()
            deadline_text = _pick_text(raw_item, deadline_field, deadline_iso_field)
            opening_text = _pick_text(raw_item, opening_field, opening_iso_field)

            items.append(
                BidItem(
                    site_name=self.name,
                    source_url=detail_url,
                    title=title[:500],
                    raw_html=json.dumps(raw_item, ensure_ascii=False)[:2000],
                    item_id=item_id,
                    company_name=company_name,
                    deadline=deadline_text or "Not specified",
                    deadline_iso=str(raw_item.get(deadline_iso_field) or ""),
                    opening_date=opening_text or "Not specified",
                    published_at=str(raw_item.get(published_field) or ""),
                    region=region_name or "Not specified",
                    source_name=source_name or "Not specified",
                    bid_doc_price=bid_doc_price or "Not specified",
                    bid_bond=bid_bond or "Not specified",
                )
            )
        self.logger.info(
            "[%s] inertia_json parser: extracted %d items via path '%s'",
            self.name, len(items), path,
        )
        return items

    # ---- HTML parsing ---------------------------------------------------
    def _parse_items(self, html: str) -> list[BidItem]:
        soup = BeautifulSoup(html, "html.parser")
        base = self.url

        # Strategy A: RSS feed provided
        if self.cfg.get("rss"):
            return self._parse_rss_via_request(self.cfg["rss"], base)

        container_sel = self.cfg.get("container")
        item_sel = self.cfg.get("item_selector", "article, .bid-item, .tender, li")
        link_sel = self.cfg.get("link_selector", "a")
        title_sel = self.cfg.get("title_selector", "h2, h3, .title, a")

        # Scope to container if provided
        if container_sel:
            root = soup.select_one(container_sel) or soup.body or soup
        else:
            root = soup.body or soup

        nodes = root.select(item_sel) if root else []
        self.logger.info(
            "[%s] Found %d candidate nodes via selector '%s'",
            self.name, len(nodes), item_sel,
        )

        items: list[BidItem] = []
        seen_urls: set[str] = set()
        for node in nodes:
            link = node.select_one(link_sel)
            if not link or not link.get("href"):
                continue
            href = link.get("href").strip()
            abs_url = urljoin(base, href)
            # Ignore in-page anchors and the listing page itself
            if abs_url in seen_urls or abs_url.rstrip("/") == self.url.rstrip("/"):
                continue
            if not self._looks_like_detail_page(abs_url, node):
                continue
            seen_urls.add(abs_url)

            title_node = node.select_one(title_sel) or link
            title = self._clean_text(title_node.get_text(" "))
            if not title:
                continue

            items.append(
                BidItem(
                    site_name=self.name,
                    source_url=abs_url,
                    title=title,
                    raw_html=str(node)[:2000],
                )
            )
        return items

    def _parse_rss_via_request(self, rss_url: str, base: str) -> list[BidItem]:
        try:
            if self.session:
                resp = self.session.get(
                    rss_url,
                    headers={"User-Agent": self.user_agent},
                    timeout=30,
                )
            else:
                resp = requests.get(
                    rss_url,
                    headers={"User-Agent": self.user_agent},
                    timeout=30,
                )
            resp.raise_for_status()
        except Exception as exc:
            self.logger.error("RSS fetch failed for %s: %s", rss_url, exc)
            return []
        soup = BeautifulSoup(resp.content, "xml")
        items: list[BidItem] = []
        for entry in soup.find_all(["item", "entry"]):
            title_t = entry.find("title")
            link_t = entry.find("link")
            url = (link_t.text or "").strip() if link_t else ""
            if not url:
                continue
            url = urljoin(base, url)
            title = self._clean_text(title_t.text if title_t else "")
            items.append(
                BidItem(
                    site_name=self.name,
                    source_url=url,
                    title=title or "(no title)",
                )
            )
        self.logger.info("[%s] RSS yielded %d items", self.name, len(items))
        return items

    def _looks_like_detail_page(self, url: str, node: Any) -> bool:
        """Quick heuristic to drop nav/footer links."""
        path = urlparse(url).path.lower()
        # Heuristic: detail URLs tend to have a slug or numeric id
        if not path or path in ("/", "/home", "/news", "/bids"):
            return False
        if any(seg in path for seg in ("login", "signup", "register", "contact")):
            return False
        return True

    @staticmethod
    def _clean_text(s: str) -> str:
        s = re.sub(r"\s+", " ", s).strip()
        return s[:300]   # Cap length


# ---------------------------------------------------------------------------
# LLM filter
# ---------------------------------------------------------------------------
class LLMFilter:
    """Calls an LLM to judge each candidate bid item.

    Supports three backends (auto-selected by environment variable,
    in priority order):
      1. `GROQ_API_KEY` set → use Groq (Llama 3.3 70B, free tier
        1000 req/day). Recommended — fast (~1s/call) and generous.
      2. `GEMINI_API_KEY` set → use Google Gemini 3.8 Flash (free
        tier — but very tight rate limits, often returns 429).
      3. Otherwise → fall back to `z-ai chat` CLI (GLM-4).
    """

    # Groq's free tier offers these models. Override via env var
    # GROQ_MODEL. Defaults to llama-3.3-70b-versatile (best quality).
    # If that model is deprecated, _call_groq will automatically try
    # the GROQ_MODEL_FALLBACKS list below.
    DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"

    # Fallback chain, tried in order. Updated Dec 2026: the old llama3-*,
    # gemma2, mixtral and *-preview names are decommissioned. If all of
    # these fail, the live /v1/models list is used (chat models only).
    GROQ_MODEL_FALLBACKS = [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "meta-llama/llama-4-scout-17b-16e-instruct",
    ]

    # Names of live models that are NOT general chat models.
    GROQ_NON_CHAT_HINTS = (
        "guard", "safeguard", "whisper", "orpheus", "tts", "playai",
        "embed", "moderation", "distil-whisper",
    )

    # Models known to support JSON mode (response_format: json_object).
    # For others, we skip JSON mode and rely on prompt instructions only.
    GROQ_MODELS_WITH_JSON_MODE = {
        "llama-3.3-70b-versatile",
        "llama-3.1-70b-versatile",
        "llama-3.1-8b-instant",
    }

    # Override via env var GEMINI_MODEL if needed.
    DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"

    def __init__(self, brief: str, min_score: int, logger: logging.Logger) -> None:
        self.brief = brief.strip()
        self.min_score = min_score
        self.logger = logger
        self.groq_api_key = os.environ.get("GROQ_API_KEY", "").strip()
        self.groq_model = os.environ.get("GROQ_MODEL", self.DEFAULT_GROQ_MODEL)
        self.gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self.gemini_model = os.environ.get("GEMINI_MODEL", self.DEFAULT_GEMINI_MODEL)
        # Remember the first Groq model that works, so we don't waste
        # a round-trip on every call trying deprecated models.
        self._groq_working_model: str | None = None
        # Track whether we've already fetched the live model list from
        # Groq's /v1/models endpoint (only fetch once per agent run).
        self._groq_live_models_fetched: bool = False
        if self.groq_api_key:
            self.logger.info(
                "LLM backend: Groq (model=%s, fallbacks=%d) — free tier, 1000 req/day",
                self.groq_model, len(self.GROQ_MODEL_FALLBACKS),
            )
        elif self.gemini_api_key:
            self.logger.info(
                "LLM backend: Gemini (model=%s) — free tier (tight limits)",
                self.gemini_model,
            )
        else:
            self.logger.info(
                "LLM backend: z-ai CLI (GLM-4) — no GROQ_API_KEY/GEMINI_API_KEY in env"
            )

    SYSTEM_PROMPT_TEMPLATE = """\
You are an expert procurement analyst. You will receive a single
candidate item that has been pulled from a TENDER LISTING PAGE.
This means that, by default, the item is ALREADY a bid / tender /
procurement notice. Your job is NOT to second-guess whether it is
a bid — assume it is. Your job is to:
  1. Confirm the item is a real procurement opportunity matching
     the user-supplied relevance criteria (vs. e.g. a press
     release, blog post, or news article that accidentally slipped
     onto the listing page, OR a tender in a non-matching category
     that was mis-tagged).
  2. Categorize it.
  3. Extract deadline, budget, and a DETAILED summary.
  4. Translate any non-English (e.g. Amharic) content into English
     for the summary, but keep the original-language title verbatim.

If the item is clearly a tender / RFP / RFQ / EOI / call for
proposals / procurement notice / prequalification notice that
MATCHES the user-supplied relevance criteria — even if its title
is in a non-English language like Amharic — set is_relevant = true
and relevance_score >= 80.

If the item does NOT match the user-supplied relevance criteria
(e.g. the tender is about office supplies but the user only wants
vehicle tenders), set is_relevant = false and relevance_score = 0.

Additional user-supplied relevance criteria:
{brief}

Respond with STRICT JSON ONLY (no markdown fences, no commentary)
matching this exact schema:

{{
  "is_relevant": <bool>,
  "relevance_score": <int 0-100>,
  "category": "<one of: Construction | IT & Software | Supplies & Equipment | Consultancy | Medical | Transportation | Vehicle Purchase | Vehicle Maintenance | Other>",
  "deadline": "<ISO date YYYY-MM-DD if mentioned, else null>",
  "budget": "<raw text snippet if mentioned, else null>",
  "summary": "<4-6 sentences in English, up to 500 chars. Include: what is being procured, who is issuing it, key deadlines, and any notable terms (bid bond, document fee, etc.). Translate Amharic to English. Be specific and actionable.>"
}}
"""

    def judge(self, item: BidItem) -> LLMJudgment | None:
        # Merge system instructions into the user prompt (works for
        # all backends — Groq, Gemini, z-ai CLI).
        system_prompt = self.SYSTEM_PROMPT_TEMPLATE.format(brief=self.brief)
        user_prompt = self._build_user_prompt(item)
        combined_prompt = f"{system_prompt}\n\n--- BEGIN ITEM ---\n{user_prompt}"

        # On rate-limit errors, retrying within the same minute is
        # usually pointless (quota is exhausted for the minute). We
        # use only 2 attempts total (1 initial + 1 retry after 30s),
        # giving the quota a chance to reset without burning the
        # whole workflow timeout.
        last_err = None
        raw: str = ""
        for attempt in range(2):
            try:
                if self.groq_api_key:
                    raw = self._call_groq(combined_prompt)
                elif self.gemini_api_key:
                    raw = self._call_gemini(combined_prompt)
                else:
                    raw = self._call_zai_cli(combined_prompt)
                if raw:
                    break
            except RateLimitError as exc:
                last_err = exc
                if attempt == 0:
                    # Single retry with 30s wait — gives quota a
                    # chance to reset within the minute window.
                    self.logger.warning(
                        "LLM rate-limited for %s (retry in 30s): %s",
                        item.source_url, str(exc)[:120],
                    )
                    time.sleep(30)
                else:
                    self.logger.warning(
                        "LLM still rate-limited for %s after retry — giving up (will retry on next scheduled run)",
                        item.source_url,
                    )
            except Exception as exc:
                last_err = exc
                # For non-rate-limit errors (parsing, content filter,
                # network blip), keep the existing 3-retry logic.
                wait = 2 ** attempt   # 1s, 2s
                self.logger.warning(
                    "LLM call attempt %d failed for %s (retry in %ds): %s",
                    attempt + 1, item.source_url, wait, str(exc)[:160],
                )
                time.sleep(wait)
        else:
            self.logger.error(
                "LLM call gave up after retries for %s: %s",
                item.source_url, last_err,
            )
            return None

        parsed = self._parse_json(raw)
        if not parsed:
            self.logger.warning(
                "Could not parse LLM JSON for %s. Raw: %s",
                item.source_url, (raw or "")[:200],
            )
            return None

        # Small courtesy throttle (Groq is fast — 1s is plenty).
        time.sleep(1.0)

        return LLMJudgment(
            is_relevant=bool(parsed.get("is_relevant", False)),
            relevance_score=int(parsed.get("relevance_score", 0) or 0),
            category=str(parsed.get("category", "Other")),
            deadline=str(parsed.get("deadline") or "N/A"),
            budget=str(parsed.get("budget") or "N/A"),
            summary=str(parsed.get("summary", "")).strip(),
            raw=raw,
        )

    def _build_user_prompt(self, item: BidItem) -> str:
        snippet = item.raw_html[:1500] if item.raw_html else "(no snippet)"
        # Include ALL structured metadata so the LLM has full context.
        meta_lines = []
        if item.company_name:
            meta_lines.append(f"Issuing organization: {item.company_name}")
        if item.deadline:
            meta_lines.append(f"Bid closing date: {item.deadline}")
        if item.opening_date:
            meta_lines.append(f"Bid opening date: {item.opening_date}")
        if item.published_at:
            meta_lines.append(f"Published at: {item.published_at}")
        if item.region and item.region != "Not specified":
            meta_lines.append(f"Region: {item.region}")
        if item.source_name and item.source_name != "Not specified":
            meta_lines.append(f"Publication source: {item.source_name}")
        if item.bid_doc_price and item.bid_doc_price != "Not specified":
            meta_lines.append(f"Bid document price: {item.bid_doc_price}")
        if item.bid_bond and item.bid_bond != "Not specified":
            meta_lines.append(f"Bid bond: {item.bid_bond}")
        meta_block = "\n".join(meta_lines) if meta_lines else "(no metadata)"
        return (
            f"Title: {item.title}\n"
            f"URL: {item.source_url}\n"
            f"Metadata:\n{meta_block}\n"
            f"Raw item JSON:\n{snippet}\n"
        )

    # ---- Groq backend (recommended — fastest + most generous) -------
    def _call_groq(self, prompt: str) -> str:
        """Call Groq's OpenAI-compatible chat completions API.
        Tries the configured model first, then falls back through
        GROQ_MODEL_FALLBACKS, then finally tries models fetched live
        from Groq's /v1/models endpoint. Free tier: 1000 req/day."""

        # Build the list of models to try — the configured one first,
        # then any fallbacks not already in the list.
        models_to_try: list[str] = [self.groq_model]
        for m in self.GROQ_MODEL_FALLBACKS:
            if m not in models_to_try:
                models_to_try.append(m)

        # If we already found a working model on a previous call, try
        # that first (skip the trial-and-error dance).
        if self._groq_working_model:
            models_to_try = [self._groq_working_model] + [
                m for m in models_to_try if m != self._groq_working_model
            ]

        last_err: Exception | None = None
        for idx, model in enumerate(models_to_try):
            try:
                content = self._call_groq_with_model(model, prompt)
                # Success — cache the working model for next time.
                if self._groq_working_model != model:
                    self.logger.info(
                        "Groq: using model '%s'%s",
                        model,
                        f" (fallback #{idx})" if idx > 0 else "",
                    )
                    self._groq_working_model = model
                return content
            except _GroqModelNotFoundError as exc:
                # Model deprecated or no access — try next in chain.
                last_err = exc
                self.logger.info(
                    "Groq model '%s' not available — trying next fallback",
                    model,
                )
                continue
            except RateLimitError:
                # 429 / 503 — don't try other models; the issue is
                # quota/demand, not the model name. Re-raise.
                raise
            except Exception as exc:
                # Other errors (network, parsing) — also don't retry
                # with a different model. Surface to caller.
                raise

        # All hardcoded fallbacks failed — try the LIVE model list
        # from Groq's /v1/models endpoint as a last resort.
        if not self._groq_live_models_fetched:
            self._groq_live_models_fetched = True  # only fetch once per run
            live_models = self._fetch_groq_models_live()
            # Add only models not already tried
            new_models = [m for m in live_models if m not in models_to_try]

            for idx, model in enumerate(new_models):
                try:
                    content = self._call_groq_with_model(model, prompt)
                    self.logger.info(
                        "Groq: using model '%s' (live-list fallback #%d)",
                        model, idx,
                    )
                    self._groq_working_model = model
                    return content
                except _GroqModelNotFoundError as exc:
                    last_err = exc
                    continue
                except RateLimitError:
                    # 429/503 = quota issue, don't try other models
                    raise
                except Exception as exc:
                    # Other errors (max_tokens, content filter, etc.)
                    # Log and try next model — don't abort the whole chain
                    self.logger.info(
                        "Groq live model '%s' failed (non-model error) — trying next: %s",
                        model, str(exc)[:120],
                    )
                    last_err = exc
                    continue

        # All fallbacks exhausted — surface the last model_not_found error.
        raise RuntimeError(
            f"Groq: all {len(models_to_try)} models returned model_not_found / "
            f"decommissioned. Last error: {last_err}. "
            f"Check https://console.groq.com/docs/deprecations for current models."
        )

    def _fetch_groq_models_live(self) -> list[str]:
        """Fetch the list of currently-available models from Groq's API.
        Used as a last-resort fallback when hardcoded models all fail."""
        try:
            resp = requests.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {self.groq_api_key}"},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                models = [
                    m.get("id") for m in data.get("data", [])
                    if m.get("id")
                    and not any(h in m["id"].lower() for h in self.GROQ_NON_CHAT_HINTS)
                ]
                self.logger.info(
                    "Groq: fetched %d live models from /v1/models endpoint",
                    len(models),
                )
                return models
            else:
                self.logger.warning(
                    "Groq: /v1/models returned HTTP %d", resp.status_code
                )
        except Exception as exc:
            self.logger.warning("Groq: failed to fetch live models list: %s", exc)
        return []

    def _call_groq_with_model(self, model: str, prompt: str) -> str:
        """Single Groq call with a specific model. Raises
        _GroqModelNotFoundError if the model is decommissioned or 404."""
        url = "https://api.groq.com/openai/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.groq_api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": "You are a procurement analyst. Respond with strict JSON only."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.2,
            # 512 tokens fits all models including small preview models
            # (e.g. llama-3.2-1b-preview has max_tokens=512). Larger
            # models accept more, but 512 is enough for our JSON output.
            "max_tokens": 512 if "preview" in str(model) else 1200,
        }
        # Only enable JSON mode for models that support it (older
        # llama3-* models don't, and sending it causes a 400 error).
        if model in self.GROQ_MODELS_WITH_JSON_MODE:
            payload["response_format"] = {"type": "json_object"}

        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=30)
        except requests.exceptions.Timeout as exc:
            raise RateLimitError(f"Groq timeout: {exc}")
        except Exception as exc:
            msg = str(exc).lower()
            if "timeout" in msg or "connection" in msg or "read" in msg:
                raise RateLimitError(f"Groq connection error: {exc}")
            raise RuntimeError(f"Groq HTTP error: {exc}")

        if resp.status_code in (429, 503):
            raise RateLimitError(
                f"Groq API returned {resp.status_code} "
                f"(transient: rate-limit or high demand)"
            )
        # 404 = classic "model not found"
        if resp.status_code == 404:
            raise _GroqModelNotFoundError(
                f"Groq model '{model}' not available (404)"
            )
        # 400 might also be a model error — check the response body
        # for various "model decommissioned/deprecated/not found" markers.
        if resp.status_code == 400:
            text_lower = resp.text.lower()
            model_error_indicators = [
                "model_not_found",
                "model_decommissioned",
                "does not exist",
                "decommissioned",
                "no longer supported",
                "has been decommissioned",
                "has been deprecated",
                "is deprecated",
                "model is not",
                "model does not",
                "please refer to",  # Groq includes this in decommissioned errors
                "for a recommendation on which model",
            ]
            if any(ind in text_lower for ind in model_error_indicators):
                raise _GroqModelNotFoundError(
                    f"Groq model '{model}' decommissioned (400): {resp.text[:200]}"
                )
        if resp.status_code != 200:
            body = resp.text[:300]
            raise RuntimeError(f"Groq HTTP {resp.status_code}: {body}")
        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Groq response not JSON: {exc}")

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("Groq returned no choices")
        content = choices[0].get("message", {}).get("content", "")
        if not content:
            raise RuntimeError("Groq choice has no content")
        return content

    # ---- Gemini backend -------------------------------------------------
    def _call_gemini(self, prompt: str) -> str:
        """Call Google Gemini via REST API. Returns the model's text content."""
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.gemini_model}:generateContent?key={self.gemini_api_key}"
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            # Slightly lower temperature = more deterministic JSON output
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1024},
        }
        try:
            resp = requests.post(url, json=payload, timeout=45)
        except requests.exceptions.Timeout as exc:
            # Read/connect timeouts are transient — treat like rate-limit
            # so we get the longer 30/60/90s backoff instead of 1/2/4s.
            raise RateLimitError(f"Gemini timeout: {exc}")
        except Exception as exc:
            # Connection errors etc. — also transient on Google's side
            msg = str(exc).lower()
            if "timeout" in msg or "connection" in msg or "read" in msg:
                raise RateLimitError(f"Gemini connection error: {exc}")
            raise RuntimeError(f"Gemini HTTP error: {exc}")

        if resp.status_code in (429, 503):
            # 429 = rate-limited; 503 = high demand / temporary outage.
            # Both are transient — longer backoff is appropriate.
            raise RateLimitError(
                f"Gemini API returned {resp.status_code} "
                f"(transient: rate-limit or high demand)"
            )
        if resp.status_code != 200:
            body = resp.text[:300]
            raise RuntimeError(
                f"Gemini HTTP {resp.status_code}: {body}"
            )
        try:
            data = resp.json()
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Gemini response not JSON: {exc}")

        # Standard Gemini response shape:
        # {"candidates":[{"content":{"parts":[{"text":"..."}]}}]}
        candidates = data.get("candidates") or []
        if not candidates:
            feedback = data.get("promptFeedback") or {}
            block_reason = feedback.get("blockReason")
            raise RuntimeError(
                f"Gemini returned no candidates"
                + (f" (blockReason={block_reason})" if block_reason else "")
            )
        parts = candidates[0].get("content", {}).get("parts", [])
        if not parts:
            raise RuntimeError("Gemini candidate has no parts")
        return parts[0].get("text", "")

    # ---- z-ai CLI backend (fallback) ------------------------------------
    def _call_zai_cli(self, prompt: str) -> str:
        """Invoke `z-ai chat` via subprocess and return the assistant text."""
        cmd = [
            "z-ai", "chat",
            "--prompt", prompt,
            "-o", "/dev/stdout",
        ]
        env = os.environ.copy()
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=90, env=env,
        )
        if proc.returncode != 0:
            # Detect HTTP 429 rate-limiting for smarter backoff
            err_text = (proc.stderr or "") + (proc.stdout or "")
            if "429" in err_text or "Too many requests" in err_text:
                raise RateLimitError("z-ai API returned 429 (rate-limited)")
            raise RuntimeError(
                f"z-ai CLI exited {proc.returncode}: {proc.stderr[:300]}"
            )
        out = proc.stdout
        # The CLI prepends 🚀 status lines and appends a "✅ File saved
        # to: /dev/stdout" line — but the latter may be glued to the
        # JSON's closing `}` on the same line (e.g. `}✅ File saved...`).
        # Strategy: strip whole status lines, then truncate anything
        # from the first ✅ or 🚀 emoji encountered mid-line.
        cleaned_lines: list[str] = []
        for line in out.splitlines():
            if line.startswith("🚀") or line.startswith("❌"):
                continue
            if line.startswith("✅"):
                continue
            for marker in ("✅", "❌"):
                idx = line.find(marker)
                if idx >= 0:
                    line = line[:idx]
            cleaned_lines.append(line)
        out = "\n".join(cleaned_lines).strip()
        # Unwrap the JSON envelope: {"choices":[{"message":{"content":"..."}}]}
        try:
            data = json.loads(out)
            if isinstance(data, dict) and "choices" in data:
                return data["choices"][0]["message"]["content"]
            if isinstance(data, dict):
                return (
                    data.get("content")
                    or data.get("response")
                    or data.get("text")
                    or out
                )
        except json.JSONDecodeError:
            pass
        return out

    @staticmethod
    def _parse_json(raw: str) -> dict | None:
        if not raw:
            return None
        # Strip markdown code fences if present
        raw2 = raw.strip()
        if raw2.startswith("```"):
            raw2 = re.sub(r"^```(?:json)?\s*", "", raw2)
            raw2 = re.sub(r"\s*```$", "", raw2)
        try:
            return json.loads(raw2)
        except json.JSONDecodeError:
            # Last-ditch: try to extract first {...} block
            match = re.search(r"\{[\s\S]*\}", raw2)
            if match:
                try:
                    return json.loads(match.group(0))
                except json.JSONDecodeError:
                    pass
            return LLMFilter._salvage_json(raw2)

    @staticmethod
    def _salvage_json(raw: str) -> dict | None:
        """Recover fields from truncated or slightly malformed JSON (e.g.
        the model ran out of tokens in the middle of `summary`)."""
        rel = re.search(r'"is_relevant"\s*:\s*(true|false)', raw, re.I)
        if not rel:
            return None
        def _str(key):
            m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)' % key, raw, re.S)
            if not m:
                return None
            v = m.group(1)
            try:
                return json.loads('"%s"' % v)
            except Exception:
                return v.replace('\\"', '"')
        score = re.search(r'"relevance_score"\s*:\s*(\d+)', raw)
        out = {
            "is_relevant": rel.group(1).lower() == "true",
            "relevance_score": int(score.group(1)) if score else 0,
        }
        for k in ("category", "deadline", "budget", "summary"):
            out[k] = _str(k)
        return out


# ---------------------------------------------------------------------------
# Telegram notifier
# ---------------------------------------------------------------------------
class TelegramNotifier:
    SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"
    ANSWER_URL = "https://api.telegram.org/bot{token}/answerCallbackQuery"

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        message_template: str,
        logger: logging.Logger,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.template = message_template
        self.logger = logger

    def send_bid(self, item: BidItem, judgment: LLMJudgment) -> bool:
        # Note: the template references {source_url} as a raw URL inside a
        # Markdown link, so we deliberately do NOT escape that one.
        text = self.template.format(
            title=self._md_escape(item.title),
            category=self._md_escape(judgment.category),
            company_name=self._md_escape(item.company_name or "Not specified"),
            deadline=self._md_escape(item.deadline or judgment.deadline or "Not specified"),
            opening_date=self._md_escape(item.opening_date or "Not specified"),
            published_at=self._md_escape(item.published_at or "Not specified"),
            region=self._md_escape(item.region or "Not specified"),
            source_name=self._md_escape(item.source_name or "Not specified"),
            bid_doc_price=self._md_escape(item.bid_doc_price or "Not specified"),
            bid_bond=self._md_escape(item.bid_bond or "Not specified"),
            budget=self._md_escape(judgment.budget or "Not specified"),
            summary=self._md_escape(judgment.summary or "(no summary)"),
            source_url=item.source_url,   # raw URL — must NOT be escaped
            site_name=self._md_escape(item.site_name),
            found_at=item.found_at,
        )
        keyboard = {
            "inline_keyboard": [[
                {"text": "🔗 View original tender", "url": item.source_url},
                {"text": "✅ Mark as read", "callback_data": f"read:{item.source_url[:48]}"},
            ]]
        }
        return self._send(text, keyboard)

    def _send(self, text: str, keyboard: dict | None = None) -> bool:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": True,
        }
        if keyboard:
            payload["reply_markup"] = json.dumps(keyboard)
        try:
            resp = requests.post(
                self.SEND_URL.format(token=self.bot_token),
                json=payload, timeout=20,
            )
            data = resp.json()
            if not data.get("ok"):
                self.logger.error(
                    "Telegram API error: %s",
                    json.dumps(data, ensure_ascii=False)[:300],
                )
                # If Markdown parse failed, retry as plain text
                if "can't parse entities" in str(data.get("description", "")).lower():
                    self.logger.info("Retrying as plain text…")
                    payload.pop("parse_mode", None)
                    resp = requests.post(
                        self.SEND_URL.format(token=self.bot_token),
                        json=payload, timeout=20,
                    )
                    data = resp.json()
                    if not data.get("ok"):
                        self.logger.error("Retry failed: %s", data)
                        return False
                else:
                    return False
            return True
        except Exception as exc:
            self.logger.error("Telegram send exception: %s", exc)
            return False

    @staticmethod
    def _md_escape(s: str) -> str:
        """Escape MarkdownV1 special characters (preserving URL position)."""
        if s is None:
            return ""
        # MarkdownV1 special chars: _ * [ ]
        return str(s).replace("_", "\\_").replace("*", "\\*").replace("[", "\\[").replace("]", "\\]")


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
class BidAgent:
    def __init__(self, cfg: dict[str, Any], logger: logging.Logger) -> None:
        self.cfg = cfg
        self.logger = logger
        self.user_agent = os.environ.get(
            "USER_AGENT", "Mozilla/5.0 (compatible; BidNewsAgent/1.0)"
        )
        self.store = SentStore(cfg["db_path"], logger)
        self.filter = LLMFilter(
            brief=cfg["filter_brief"],
            min_score=cfg.get("min_relevance_score", 60),
            logger=logger,
        )
        self.telegram = self._maybe_init_telegram()
        # DashboardWriter publishes each sent tender to a static web page
        # so the user can view all alerts in a browser (mirroring Telegram).
        # Files live alongside the SQLite DB so they share the same cache
        # lifecycle on GitHub Actions.
        data_dir = os.path.dirname(cfg["db_path"])
        self.dashboard = DashboardWriter(
            jsonl_path=os.path.join(data_dir, "tenders.jsonl"),
            html_path=os.path.join(data_dir, "index.html"),
            logger=logger,
        )

    def _maybe_init_telegram(self) -> TelegramNotifier | None:
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id or token.startswith("your_"):
            self.logger.warning(
                "Telegram credentials not configured — notifications disabled."
            )
            return None
        return TelegramNotifier(
            bot_token=token,
            chat_id=chat_id,
            message_template=self.cfg["message_template"],
            logger=self.logger,
        )

    # ---- Single run cycle ------------------------------------------------
    def run_once(self, dry_run: bool = False) -> dict[str, int]:
        stats = {"scraped": 0, "new": 0, "sent": 0, "skipped": 0, "errors": 0}
        for site_cfg in self.cfg.get("sites", []):
            try:
                # Authenticate if the site declares a `login` block
                session = self._maybe_login(site_cfg)

                scraper = SiteScraper(
                    site_cfg, self.user_agent, self.logger, session=session,
                )
                items = scraper.fetch_items()
                stats["scraped"] += len(items)
                self.logger.info(
                    "Scraped %d items from %s", len(items), scraper.name
                )

                max_items = self.cfg.get("max_items_per_run", 20)
                if len(items) > max_items:
                    self.logger.warning(
                        "Site returned %d items (cap=%d) — processing first %d only.",
                        len(items), max_items, max_items,
                    )
                    items = items[:max_items]

                for item in items:
                    if self.store.already_sent(item.source_url):
                        stats["skipped"] += 1
                        continue
                    stats["new"] += 1

                    judgment = self.filter.judge(item)
                    if judgment is None:
                        stats["errors"] += 1
                        continue
                    if not judgment.is_relevant or judgment.relevance_score < self.filter.min_score:
                        self.logger.info(
                            "Skip (not relevant, score=%d): %s",
                            judgment.relevance_score, item.title[:80],
                        )
                        # Still mark as seen so we don't re-judge every cycle
                        self.store.mark_sent(
                            item.source_url, item.title, "irrelevant", item.site_name
                        )
                        stats["skipped"] += 1
                        continue

                    if dry_run:
                        self.logger.info(
                            "[DRY] Would send: %s (%s, score=%d)",
                            item.title[:80], judgment.category, judgment.relevance_score
                        )
                        self.store.mark_sent(
                            item.source_url, item.title, judgment.category, item.site_name
                        )
                        stats["sent"] += 1
                        continue

                    if not self.telegram:
                        self.logger.error(
                            "Cannot send — Telegram not configured. Item: %s",
                            item.source_url,
                        )
                        stats["errors"] += 1
                        continue

                    ok = self.telegram.send_bid(item, judgment)
                    if ok:
                        self.store.mark_sent(
                            item.source_url, item.title, judgment.category, item.site_name
                        )
                        # Also append to the web dashboard's JSON log
                        # so the user can see this tender in a browser.
                        try:
                            self.dashboard.append_tender(item, judgment)
                        except Exception as exc:
                            self.logger.warning(
                                "Dashboard append failed for %s: %s",
                                item.source_url, exc,
                            )
                        stats["sent"] += 1
                        self.logger.info(
                            "Sent: %s (%s, score=%d)",
                            item.title[:80], judgment.category, judgment.relevance_score
                        )
                    else:
                        stats["errors"] += 1
                    # Light throttle to be polite to Telegram
                    time.sleep(1)
            except Exception:
                self.logger.error("Site run failed:\n%s", traceback.format_exc())
                stats["errors"] += 1

        # Regenerate the static HTML dashboard from the JSON log so the
        # web page reflects all sent tenders (including any from this run).
        try:
            site_name = (self.cfg.get("sites") or [{}])[0].get("name", "Bid News Agent")
            self.dashboard.regenerate_html(site_name=site_name)
        except Exception as exc:
            self.logger.warning("Dashboard HTML regenerate failed: %s", exc)

        self.logger.info("Cycle complete: %s", stats)
        return stats

    def _maybe_login(self, site_cfg: dict[str, Any]) -> requests.Session | None:
        """If the site declares a `login` block, authenticate and return
        an authenticated session. Otherwise return None (no auth)."""
        login_cfg = site_cfg.get("login")
        if not login_cfg:
            return None
        authenticator = LoginAuthenticator(
            login_cfg=login_cfg,
            user_agent=self.user_agent,
            logger=self.logger,
        )
        return authenticator.login()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Bid News Agent")
    parser.add_argument("--daemon", action="store_true",
                        help="Run forever on the configured interval.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Fetch and judge, but do not send Telegram messages.")
    args = parser.parse_args()

    load_dotenv(ENV_PATH)
    cfg = load_config()
    logger = setup_logging(cfg["log_file"], cfg.get("log_level", "INFO"))
    logger.info("===== Bid News Agent starting =====")
    logger.info("Mode: %s", "daemon" if args.daemon else "single")
    logger.info("Dry-run: %s", args.dry_run)

    agent = BidAgent(cfg, logger)

    if args.daemon:
        interval = int(cfg.get("run_interval_minutes", 30)) * 60
        logger.info("Daemon interval: %d seconds", interval)
        try:
            while True:
                agent.run_once(dry_run=args.dry_run)
                logger.info("Sleeping %d seconds…", interval)
                time.sleep(interval)
        except KeyboardInterrupt:
            logger.info("Received Ctrl-C, exiting cleanly.")
        finally:
            agent.store.close()
    else:
        agent.run_once(dry_run=args.dry_run)
        agent.store.close()

    logger.info("===== Bid News Agent finished =====")
    return 0


if __name__ == "__main__":
    sys.exit(main())

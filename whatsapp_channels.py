"""Import hiring posts from WhatsApp channels with a saved WhatsApp Web session.

WhatsApp channels have no public feed: the public channel page only exposes the
channel description, and the message stream is rendered inside the logged-in
WhatsApp Web app.  This module therefore drives Playwright with the same
persistent Chrome profile used by ``auto_applier.py``:

1. open web.whatsapp.com and reuse the saved session (QR scan on first run),
2. open each configured channel,
3. scroll the message pane while collecting outbound links and the post text
   around them (the list is virtualised, so links are collected during the
   scroll rather than only at the end),
4. unwrap WhatsApp's ``l.wl.co`` shortener and turn every unique link into a
   normalised ``Job``.

Filtering stays in ``matcher.py``; nothing here decides relevance.
"""

from __future__ import annotations

import base64
import logging
import re
import sys
import time
import unicodedata
import urllib.parse
from typing import Any, Iterable

from bs4 import BeautifulSoup
from curl_cffi import requests as http

from config_loader import AppConfig, WhatsAppChannel
from models import Job
from utils import job_id_for, normalize_url, safe_str, strip_html, truncate

WHATSAPP_WEB = "https://web.whatsapp.com/"

# Hosts that are never a job posting: social profiles, app stores, WhatsApp's
# own links and the channel's media CDN.
_SKIP_HOSTS = (
    "whatsapp.com",
    "whatsapp.net",
    "wa.me",
    "facebook.com",
    "fb.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "youtu.be",
    "t.me",
    "telegram.me",
    "telegram.org",
    "play.google.com",
    "apps.apple.com",
    "l.wl.co",
    # Auto-linked degree abbreviations ("B.Tech" becomes http://b.tech/).
    "b.tech",
    "b.sc",
    "m.sc",
    "b.e",
    "m.e",
    "bca",
    "mca",
    "b.com",
    "m.com",
    "btech",
    "bsc",
    "msc",
)

# Hosts where the message text has to supply title/company: pages are either
# login-walled or too generic to describe the role.
_NO_METADATA_HOSTS = (
    "linkedin.com",
    "instagram.com",
    "facebook.com",
    "twitter.com",
    "x.com",
)

# Hosts whose domain is not a company name (forms, shorteners, ATS tenants).
_GENERIC_COMPANY_HOSTS = (
    "docs.google.com",
    "forms.gle",
    "google.com",
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "linkedin.com",
    "myworkdayjobs.com",
    "myworkdaysite.com",
    "keka.com",
    "zohorecruit.in",
    "zohorecruit.com",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
)

_GENERIC_COMPANY_NAMES = {
    "google docs",
    "google forms",
    "linkedin",
    "youtube",
    "instagram",
    "facebook",
    "medium",
    "notion",
    "github",
    "docs.google.com",
    "keka",
    "greenhouse",
    "myworkdayjobs",
    "zohorecruit",
}

_EMOJI_RE = re.compile(
    "["
    "\U0001f000-\U0001faff"
    "\U00002700-\U000027bf"
    "\U0001f1e6-\U0001f1ff"
    "\U00002600-\U000026ff"
    "\U0000fe0f"
    "\U0000200d"
    "]+"
)
_SPACE_RE = re.compile(r"\s+")
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

_EXP_RANGE_RE = re.compile(
    r"(?<!\d)(\d{1,2}(?:\.\d+)?)\s*"
    r"(?:-|–|—|\u2010|\u2011|\u2012|\u2212|to)\s*(\d{1,2}(?:\.\d+)?)"
    r"\s*\+?\s*(?:years?|yrs?|yoe)",
    re.IGNORECASE,
)
_EXP_PLUS_RE = re.compile(
    r"(?<!\d)(\d{1,2}(?:\.\d+)?)\s*\+\s*(?:years?|yrs?|yoe)", re.IGNORECASE
)
_EXP_SINGLE_RE = re.compile(
    r"(?<!\d)(\d{1,2}(?:\.\d+)?)\s*\+?\s*(?:years?|yrs?)\s+"
    r"(?:of\s+)?(?:experience|exp)",
    re.IGNORECASE,
)

# WhatsApp renders a link-preview card above the post; its file-size badge leaks
# into the bubble's innerText as a line such as "82 kB".
_PREVIEW_SIZE_RE = re.compile(
    r"^\s*\d+(?:[.,]\d+)?\s*(?:kb|mb|gb|bytes?)\s*$", re.IGNORECASE
)

_TITLE_LABELS = (
    r"job\s*title|role\s*/\s*title|position\s*/\s*title|job\s*role|job\s*position|"
    r"title|role|position|designation|hiring\s*for|opening\s*for|post"
)
_COMPANY_LABELS = (
    r"company(?:\s*name)?|organisation(?:\s*name)?|organization(?:\s*name)?|"
    r"employer|hiring\s*company|client"
)
_LOCATION_LABELS = r"location|job\s*location|work\s*location|city|base\s*location"
_EXPERIENCE_LABELS = r"experience|exp|yoe|eligibility|years?\s*of\s*experience"
_ANY_LABEL = (
    rf"(?:{_TITLE_LABELS}|{_COMPANY_LABELS}|{_LOCATION_LABELS}|"
    rf"{_EXPERIENCE_LABELS}|qualification|batch|eligible|salary|ctc|stipend)"
)

_ROLE_HINTS = (
    "python",
    "data engineer",
    "data platform",
    "data warehouse",
    "data infrastructure",
    "analytics engineer",
    "big data",
    "etl",
    "backend",
    "back end",
    "back-end",
    "django",
    "fastapi",
    "flask",
    "api",
    "software engineer",
    "software developer",
    "developer",
    "engineer",
    "sql",
    "spark",
    "pyspark",
    "airflow",
    "dbt",
    "kafka",
    "snowflake",
    "databricks",
    "pipeline",
)

_GENERIC_TITLE_LINES = {
    "hiring",
    "hiring alert",
    "job alert",
    "job opening",
    "job openings",
    "we are hiring",
    "urgent hiring",
    "urgent requirement",
    "urgent opening",
    "immediate opening",
    "immediate hiring",
    "apply now",
    "apply here",
    "referrals",
    "referral",
    "opportunity",
    "opportunities",
    "hello",
    "hi",
    "dear candidates",
    "dear all",
    "hello connections",
    "hello everyone",
    "greetings",
    "greetings of the day",
    "good morning",
}

# Runs in the page: find the scrollable container that holds the messages.
_SCROLLER_JS = """() => {
  let anchors = Array.from(document.querySelectorAll('div.copyable-text a[href^="http"]'));
  if (!anchors.length) {
    anchors = Array.from(document.querySelectorAll('a[href^="http"]'));
  }
  for (const a of anchors) {
    let node = a.parentElement;
    while (node && node !== document.body) {
      const style = getComputedStyle(node);
      const scrollable = style.overflowY === 'auto' || style.overflowY === 'scroll';
      if (scrollable && node.scrollHeight > node.clientHeight + 40) return node;
      node = node.parentElement;
    }
  }
  let best = null;
  document.querySelectorAll('div').forEach(el => {
    const style = getComputedStyle(el);
    if ((style.overflowY === 'auto' || style.overflowY === 'scroll') &&
        el.scrollHeight > el.clientHeight + 40) {
      if (!best || el.scrollHeight > best.scrollHeight) best = el;
    }
  });
  return best;
}"""

# Runs in the page: pair every anchor with the text of its message bubble.
_EXTRACT_JS = """(root) => {
  root = root || document;
  const out = [];
  const seen = new Set();
  const anchors = Array.from(root.querySelectorAll('a[href]'));
  for (const a of anchors) {
    const href = a.href || '';
    if (!/^https?:/i.test(href)) continue;
    let bubble = null;
    try { bubble = a.closest('[data-id], div.copyable-text, div[role="article"]'); } catch (e) {}
    let text = '';
    if (bubble) {
      text = (bubble.innerText || '').trim();
    } else {
      let node = a.parentElement;
      let best = '';
      for (let i = 0; i < 8 && node; i++) {
        const t = (node.innerText || '').trim();
        if (t.length >= 20 && t.length <= 4000) best = t;
        if (t.length > 4000) break;
        node = node.parentElement;
      }
      text = best;
    }
    const key = href + '|' + text.slice(0, 160);
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({href, text});
  }
  return out;
}"""

# Runs in the page: message text, used to catch URLs rendered without an anchor.
_TEXT_JS = """(root) => {
  root = root || document;
  const out = [];
  const seen = new Set();
  root.querySelectorAll('div.copyable-text, div[data-id]').forEach(el => {
    const t = (el.innerText || '').trim();
    if (t && !seen.has(t)) { seen.add(t); out.push(t); }
  });
  return out;
}"""


# --------------------------------------------------------------------------- #
# Small text helpers
# --------------------------------------------------------------------------- #
def _plain_message(value: str) -> str:
    """Normalise a channel post while preserving its line breaks."""

    text = unicodedata.normalize("NFKC", safe_str(value))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u200b", "").replace("\xa0", " ")
    lines = [
        line.rstrip()
        for line in text.splitlines()
        if not _PREVIEW_SIZE_RE.match(line)
    ]
    return "\n".join(lines).strip()


def _clean_line(value: str) -> str:
    text = unicodedata.normalize("NFKC", safe_str(value))
    text = _EMOJI_RE.sub(" ", text)
    text = _SPACE_RE.sub(" ", text).strip()
    return re.sub(r"^[^\w@(]+", "", text).strip()


def _labeled(text: str, labels: str) -> str:
    for line in text.splitlines():
        cleaned = _clean_line(line)
        match = re.match(rf"^(?:{labels})\s*[:\-–—]\s*(.+)$", cleaned, re.IGNORECASE)
        if match:
            value = match.group(1).strip()
            # Compact posts put several labels on one line; keep only this field.
            value = re.split(
                rf"\s+(?:{_ANY_LABEL})\s*[:\-–—]", value, maxsplit=1, flags=re.IGNORECASE
            )[0].strip()
            if value:
                return value
    return ""


def _clean_title(value: str) -> str:
    text = _clean_line(value)
    if not text or _PREVIEW_SIZE_RE.match(text):
        return ""
    # "Apple is Hiring | Junior Fullstack Engineer" -> the role only.
    text = re.sub(
        r"^.{2,60}?\s+(?:is\s+)?hiring(?:\s+for)?\s*[|:\-–—]\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?i)\b(apply\s*(?:now|here|link|via)?|dm\s*(?:me|us)?|"
        r"comment|share|forward(?:ed)?)\b.*$",
        "",
        text,
    ).strip(" -|,.:;")
    text = re.sub(r"[\s\-–—|,:;(]+$", "", text)
    return truncate(text, 140)


def _clean_company(value: str) -> str:
    text = _clean_line(value)
    text = re.sub(r"(?i)\b(apply\s*(?:now|here|link)?)\b.*$", "", text).strip(" -|,.:;")
    # Link previews often repeat the name ("Palo Alto Networks Alto Networks").
    text = re.sub(r"\b(.{3,30}?)\s+\1\b", r"\1", text, flags=re.IGNORECASE)
    return truncate(text, 80)


def _clean_meta_title(value: str) -> str:
    text = _clean_line(value)
    return re.sub(
        r"\s*[|\-–—]\s*(?:LinkedIn|Indeed|Naukri|Glassdoor|Google Forms|Wellfound|"
        r"Cutshort|Foundit)\s*$",
        "",
        text,
        flags=re.IGNORECASE,
    ).strip()


def _experience_from_text(text: str) -> str | None:
    match = _EXP_RANGE_RE.search(text or "")
    if match:
        low, high = match.group(1), match.group(2)
        if low != high:
            return f"{low}-{high} years"
        return f"{low}+ years"
    match = _EXP_PLUS_RE.search(text or "")
    if match:
        return f"{match.group(1)}+ years"
    match = _EXP_SINGLE_RE.search(text or "")
    if match:
        return f"{match.group(1)}+ years"
    if re.search(r"\bfresher|\bfreshers\b", text or "", re.IGNORECASE):
        # "Freshers / Experienced" is open to all levels; treat it as unknown
        # instead of rejecting the role as a 0-1 year opening.
        if re.search(r"\bexperienced\b", text or "", re.IGNORECASE):
            return None
        return "0-1 years"
    return None


def _location_from_text(text: str, config: AppConfig) -> str:
    low = (text or "").lower()
    for city in config.filters.allowed_cities:
        if city and city in low:
            return city.title()
    for city in (
        "bengaluru",
        "bangalore",
        "hyderabad",
        "pune",
        "chennai",
        "mumbai",
        "gurugram",
        "gurgaon",
        "noida",
        "kolkata",
        "ahmedabad",
        "coimbatore",
        "kochi",
        "indore",
        "jaipur",
        "chandigarh",
        "nagpur",
        "bhopal",
    ):
        if city in low:
            return city.title()
    if "remote" in low or "work from home" in low or "wfh" in low:
        return "Remote"
    return "India"


def _company_from_host(url: str) -> str:
    host = (urllib.parse.urlsplit(url).netloc or "").lower()
    if not host or any(host == item or host.endswith("." + item) for item in _GENERIC_COMPANY_HOSTS):
        return ""
    parts = [part for part in host.split(".") if part]
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "ac", "gov"}:
        name = parts[-3]
    elif len(parts) >= 2:
        name = parts[-2]
    else:
        name = host
    return name.replace("-", " ").title() if name else ""


def _company_from_ats(url: str) -> str:
    """Derive the employer from common ATS URL shapes."""

    parts = urllib.parse.urlsplit(url)
    host = (parts.netloc or "").lower()
    segments = [segment for segment in parts.path.split("/") if segment]

    if host.endswith(("myworkdayjobs.com", "myworkdaysite.com", "keka.com")):
        subdomain = host.split(".")[0]
        if subdomain and subdomain not in {"www", "jobs", "careers"}:
            return subdomain.replace("-", " ").title()
    if any(
        host.endswith(suffix)
        for suffix in (
            "greenhouse.io",
            "lever.co",
            "ashbyhq.com",
            "workable.com",
            "recruitee.com",
            "smartrecruiters.com",
            "breezy.hr",
            "teamtailor.com",
        )
    ):
        if segments:
            return segments[0].replace("-", " ").title()
    return ""


def _company_from_text(text: str) -> str:
    """Catch the common "X is hiring" / "X Hiring" post opener."""

    for line in text.splitlines():
        cleaned = _clean_line(line)
        if not cleaned:
            continue
        match = re.match(r"^(.{2,60}?)\s+(?:is\s+)?hiring\b", cleaned, re.IGNORECASE)
        if not match:
            continue
        name = match.group(1).strip(" -|,.:;")
        low = name.lower()
        if not name or low in _GENERIC_COMPANY_NAMES:
            continue
        if low.startswith(("we ", "we're ", "urgent ", "job ", "multiple ")):
            continue
        return _clean_company(name)
    return ""


def _has_role_hint(low: str) -> bool:
    """Whole-word role hints, so ``api`` does not match ``capital``."""

    for hint in _ROLE_HINTS:
        pattern = rf"(?<![a-z0-9]){re.escape(hint)}(?![a-z0-9])"
        if re.search(pattern, low):
            return True
    return False


def _role_title_from_text(text: str) -> str:
    """Return the first line that actually looks like a role title."""

    for line in [_clean_line(line) for line in text.splitlines()]:
        if not 3 <= len(line) <= 160:
            continue
        low = line.lower()
        if re.match(rf"^(?:{_ANY_LABEL})\s*[:\-–—]", low):
            continue
        if low in _GENERIC_TITLE_LINES:
            continue
        if _has_role_hint(low):
            return _clean_title(line)
    return ""


def _title_from_text(text: str) -> str:
    role = _role_title_from_text(text)
    if role:
        return role
    lines = [_clean_line(line) for line in text.splitlines()]
    lines = [line for line in lines if 3 <= len(line) <= 160]
    for line in lines:
        low = line.lower()
        if low in _GENERIC_TITLE_LINES:
            continue
        if re.match(rf"^(?:{_ANY_LABEL})\s*[:\-–—]", low):
            continue
        return _clean_title(line)
    return ""


# --------------------------------------------------------------------------- #
# Link handling
# --------------------------------------------------------------------------- #
def _b64decode(value: str) -> str:
    padded = value + "=" * (-len(value) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            decoded = decoder(padded).decode("utf-8", "ignore")
        except Exception:
            continue
        if decoded.startswith("http"):
            return decoded
    return ""


def _unwrap_link(href: str) -> str:
    """Decode WhatsApp's ``l.wl.co/l?u=<base64>`` outbound-link wrapper."""

    url = safe_str(href)
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    if "l.wl.co" in parts.netloc.lower():
        query = urllib.parse.parse_qs(parts.query)
        raw = (query.get("u") or [""])[0]
        if raw:
            for candidate in (raw, urllib.parse.unquote(raw)):
                decoded = _b64decode(candidate)
                if decoded:
                    return decoded
    return url


def _is_skippable(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    host = (parts.netloc or "").lower()
    if not host:
        return True
    if any(host == item or host.endswith("." + item) for item in _SKIP_HOSTS):
        return True
    path = (parts.path or "").lower()
    if host.endswith("linkedin.com") and path.startswith(("/in/", "/company/", "/school/")):
        return True
    return False


# --------------------------------------------------------------------------- #
# Link metadata (title/description for links whose message text is thin)
# --------------------------------------------------------------------------- #
def _meta_content(soup: BeautifulSoup, **attrs: str) -> str:
    tag = soup.find("meta", attrs=attrs)
    return safe_str(tag.get("content")) if tag else ""


def _fetch_metadata(
    session: http.Session,
    url: str,
    config: AppConfig,
    logger: logging.Logger,
    cache: dict[str, dict[str, str]],
    budget: dict[str, int],
) -> dict[str, str]:
    if url in cache:
        return cache[url]
    info: dict[str, str] = {}
    host = (urllib.parse.urlsplit(url).netloc or "").lower()
    cache[url] = info
    if budget["metadata"] <= 0:
        return info
    if any(host == item or host.endswith("." + item) for item in _NO_METADATA_HOSTS):
        return info

    budget["metadata"] -= 1
    try:
        response = session.get(
            url,
            impersonate="chrome",
            timeout=max(5, int(config.whatsapp.metadata_timeout_seconds)),
            allow_redirects=True,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        if response.status_code != 200:
            logger.debug("WhatsApp link %s returned HTTP %s", url, response.status_code)
            return info
        content_type = response.headers.get("content-type", "")
        if "html" not in content_type.lower():
            return info

        soup = BeautifulSoup(response.text[:500000], "html.parser")
        title = _clean_meta_title(
            _meta_content(soup, property="og:title")
            or _meta_content(soup, name="twitter:title")
            or (soup.title.get_text(" ", strip=True) if soup.title else "")
        )
        site_name = _clean_company(_meta_content(soup, property="og:site_name"))
        description = strip_html(
            _meta_content(soup, property="og:description")
            or _meta_content(soup, name="description")
            or _meta_content(soup, name="twitter:description")
        )
        if title:
            info["title"] = title
        if site_name and site_name.lower() not in _GENERIC_COMPANY_NAMES:
            info["site_name"] = site_name
        if description:
            info["description"] = truncate(description, 2000)
    except Exception as exc:  # network errors, timeouts, odd markup
        logger.debug("WhatsApp link metadata failed for %s: %s: %s", url, type(exc).__name__, exc)
    return info


# --------------------------------------------------------------------------- #
# Job construction
# --------------------------------------------------------------------------- #
def _build_job(
    url: str,
    text: str,
    meta: dict[str, str],
    channel: WhatsAppChannel,
    config: AppConfig,
) -> Job | None:
    body = _plain_message(text)
    if not body and not meta:
        return None

    title = (
        _clean_title(_labeled(body, _TITLE_LABELS))
        or _role_title_from_text(body)
        or _clean_meta_title(meta.get("title", ""))
        or _title_from_text(body)
    )
    if not title:
        return None

    company = (
        _clean_company(_labeled(body, _COMPANY_LABELS))
        or _company_from_text(body)
        or _clean_company(meta.get("site_name", ""))
        or _company_from_ats(url)
        or _company_from_host(url)
        or channel.name
    )
    if not company:
        company = channel.name or "WhatsApp channel"

    location = _labeled(body, _LOCATION_LABELS) or _location_from_text(body, config)
    location = _clean_line(location) or "India"
    experience = _experience_from_text(
        _labeled(body, _EXPERIENCE_LABELS)
    ) or _experience_from_text(body)
    remote = bool(
        re.search(r"\b(remote|work\s*from\s*home|wfh|anywhere)\b", f"{title} {location} {body}", re.IGNORECASE)
    )

    description_parts: list[str] = []
    if body:
        description_parts.append(body)
    if meta.get("description") and meta["description"] not in body:
        description_parts.append(meta["description"])

    return Job(
        id=job_id_for("whatsapp", None, url),
        title=title,
        company=company,
        location=location,
        is_remote=remote,
        job_url=normalize_url(url),
        description=truncate("\n\n".join(part for part in description_parts if part), 12000),
        is_easy_apply=False,
        site="whatsapp",
        experience_range=experience,
        skills="",
        search_query=f"whatsapp:{channel.name}",
    )


# --------------------------------------------------------------------------- #
# Browser automation
# --------------------------------------------------------------------------- #
def _start_browser(config: AppConfig, logger: logging.Logger) -> tuple[Any, Any, Any]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "Playwright is not installed. Run: pip install -r requirements.txt "
            "&& playwright install chromium"
        ) from exc

    app = config.application
    profile_dir = app.browser_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)

    headless = config.whatsapp.headless
    if headless is None:
        headless = app.headless

    playwright = sync_playwright().start()
    launch_kwargs: dict[str, Any] = {
        "user_data_dir": str(profile_dir),
        "headless": bool(headless),
        "locale": app.locale,
        "timezone_id": app.timezone_id,
        "accept_downloads": True,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--start-maximized",
        ],
        "viewport": {"width": 1440, "height": 900} if headless else None,
    }

    try:
        if app.browser_channel:
            try:
                context = playwright.chromium.launch_persistent_context(
                    channel=app.browser_channel, **launch_kwargs
                )
            except Exception as exc:
                logger.warning(
                    "Browser channel %r unavailable (%s); using bundled Chromium",
                    app.browser_channel,
                    exc,
                )
                context = playwright.chromium.launch_persistent_context(**launch_kwargs)
        else:
            context = playwright.chromium.launch_persistent_context(**launch_kwargs)
    except Exception:
        playwright.stop()
        raise

    context.set_default_timeout(app.step_timeout_ms)
    context.set_default_navigation_timeout(app.navigation_timeout_ms)
    page = context.pages[0] if context.pages else context.new_page()
    logger.info("WhatsApp browser started (profile=%s, headless=%s)", profile_dir, headless)
    return playwright, context, page


def _logged_in(page: Any) -> bool:
    for selector in (
        "#pane-side",
        'div[aria-label="Chat list"]',
        'header [data-testid="menu-bar"]',
    ):
        try:
            locator = page.locator(selector)
            if locator.count() and locator.first.is_visible():
                return True
        except Exception:
            continue
    try:
        # Channel/message view may hide the chat list; rendered rows still mean
        # the session is alive.
        if page.locator("div[data-id]").count() > 0:
            return True
    except Exception:
        pass
    return False


def _ensure_login(page: Any, config: AppConfig, logger: logging.Logger) -> None:
    page.goto(WHATSAPP_WEB, wait_until="domcontentloaded")

    # A saved session still needs several seconds to restore the chat list,
    # especially in headless mode. Poll before assuming a QR is required.
    restore_deadline = time.time() + 20
    while time.time() < restore_deadline:
        if _logged_in(page):
            logger.info("WhatsApp Web session found")
            return
        page.wait_for_timeout(1000)

    headless = config.whatsapp.headless
    if headless is None:
        headless = config.application.headless
    if headless:
        raise RuntimeError(
            "WhatsApp Web is not signed in and the browser is headless. "
            "Run `python main.py channels` with a visible browser once to scan the QR code."
        )

    interactive = bool(sys.stdin is not None and sys.stdin.isatty())
    if not interactive:
        raise RuntimeError(
            "WhatsApp Web is not signed in and this run is non-interactive. "
            "Run `python main.py channels` in a terminal once to scan the QR code."
        )

    logger.info(
        "WhatsApp Web is not signed in. Scan the QR code in the browser window "
        "(up to %ds).",
        int(config.whatsapp.login_wait_seconds),
    )
    deadline = time.time() + max(30, int(config.whatsapp.login_wait_seconds))
    while time.time() < deadline:
        page.wait_for_timeout(2000)
        if _logged_in(page):
            logger.info("WhatsApp Web signed in; session saved to the browser profile")
            return
    raise RuntimeError(
        "WhatsApp Web sign-in timed out. Re-run `python main.py channels` and scan the QR code."
    )


def _channel_url(url: str) -> str:
    """Turn a public channel link into the WhatsApp Web invite route.

    ``web.whatsapp.com/channel/<id>`` redirects to the chat list; the route the
    desktop app actually honours is the ``accept`` invite URL used by the
    "View in WhatsApp" button on the public preview page.
    """

    raw = safe_str(url)
    marker = "whatsapp.com/channel/"
    if marker in raw:
        channel_id = raw.split(marker, 1)[1].split("?", 1)[0].strip("/")
        return (
            "https://web.whatsapp.com/accept?"
            f"channel_invite_code={channel_id}&source_surface="
        )
    return raw


def _merge_items(target: dict[str, str], items: Iterable[dict[str, Any]]) -> None:
    for item in items:
        if not isinstance(item, dict):
            continue
        href = safe_str(item.get("href"))
        if not href:
            continue
        text = safe_str(item.get("text"))
        key = f"{href}|{text[:160]}"
        target.setdefault(key, text)


def _collect_channel(
    page: Any,
    channel: WhatsAppChannel,
    config: AppConfig,
    logger: logging.Logger,
) -> dict[str, str]:
    target = _channel_url(channel.url)
    timeout = max(60000, int(config.application.navigation_timeout_ms))
    for attempt in (1, 2):
        try:
            page.goto(target, wait_until="domcontentloaded", timeout=timeout)
            break
        except Exception as exc:
            if attempt == 2:
                raise
            logger.warning(
                "WhatsApp %s: navigation timed out, retrying (%s)",
                channel.name,
                type(exc).__name__,
            )
            page.wait_for_timeout(3000)

    # The invite route lands on the app shell and opens the channel asynchronously.
    # Wait for real post text; the sidebar's data-id rows appear even before the
    # channel has loaded and would otherwise make the wait succeed too early.
    deadline = time.time() + 20
    loaded = False
    while time.time() < deadline:
        try:
            if page.locator("div.copyable-text").count() > 0:
                loaded = True
                break
        except Exception:
            pass
        page.wait_for_timeout(1000)
    if not loaded:
        logger.warning("WhatsApp %s: no channel message text appeared", channel.name)
    page.wait_for_timeout(1500)

    if not _logged_in(page):
        raise RuntimeError(
            f"WhatsApp session is not available while opening {channel.name}"
        )

    max_scrolls = int(channel.max_scrolls or config.whatsapp.max_scrolls)
    pause_ms = int(max(0.2, float(config.whatsapp.scroll_pause_seconds)) * 1000)
    limit = max(1, int(config.whatsapp.max_links_per_channel))
    items: dict[str, str] = {}

    try:
        scroller = page.evaluate_handle(_SCROLLER_JS).as_element()
    except Exception:
        scroller = None
    if scroller is None:
        logger.warning("WhatsApp %s: could not find the message scroller", channel.name)

    def extract(script: str) -> list[Any]:
        """Run a script against the message pane, falling back to the page."""

        if scroller is not None:
            try:
                return scroller.evaluate(script) or []
            except Exception:
                pass
        try:
            return page.evaluate(script, None) or []
        except Exception:
            return []

    last_height = -1
    for step in range(max_scrolls + 1):
        _merge_items(items, extract(_EXTRACT_JS))

        # Some channel posts render a URL as plain text rather than an anchor.
        for block in extract(_TEXT_JS):
            for raw_url in _URL_RE.findall(safe_str(block)):
                raw_url = raw_url.rstrip(".,;:!?)]}\"'")
                _merge_items(items, [{"href": raw_url, "text": block}])

        if len(items) >= limit:
            break
        if scroller is None:
            break

        try:
            info = scroller.evaluate(
                "el => ({top: el.scrollTop, height: el.scrollHeight, client: el.clientHeight})"
            )
        except Exception:
            break
        top = int(info.get("top") or 0)
        height = int(info.get("height") or 0)
        if step > 1 and top <= 0 and height == last_height:
            break
        last_height = height
        try:
            scroller.evaluate(
                "el => { el.scrollTop = Math.max(0, el.scrollTop - Math.max(400, el.clientHeight)); }"
            )
        except Exception:
            break
        page.wait_for_timeout(pause_ms)

    logger.info("WhatsApp %s: collected %d link(s)", channel.name, len(items))
    return items


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def fetch_whatsapp_jobs(config: AppConfig, logger: logging.Logger) -> list[Job]:
    """Open every configured channel and normalise the hiring links it contains."""

    channels = [
        channel
        for channel in config.whatsapp.channels
        if channel.enabled and safe_str(channel.url)
    ]
    if not channels:
        logger.warning("WhatsApp: no channels configured")
        return []

    playwright: Any = None
    context: Any = None
    session = http.Session(impersonate="chrome")
    budget = {"metadata": max(0, int(config.whatsapp.metadata_max_fetches))}
    cache: dict[str, dict[str, str]] = {}
    jobs: list[Job] = []

    try:
        playwright, context, page = _start_browser(config, logger)
        _ensure_login(page, config, logger)

        for channel in channels:
            try:
                items = _collect_channel(page, channel, config, logger)
            except Exception as exc:
                logger.error(
                    "WhatsApp channel %s failed: %s: %s",
                    channel.name,
                    type(exc).__name__,
                    exc,
                )
                continue

            for href, text in items.items():
                url = _unwrap_link(href)
                if not url or _is_skippable(url):
                    continue
                url = normalize_url(url)

                body = _plain_message(text)
                need_metadata = not (
                    _labeled(body, _TITLE_LABELS) or _role_title_from_text(body)
                ) or not _labeled(body, _COMPANY_LABELS)
                meta: dict[str, str] = {}
                if config.whatsapp.fetch_link_metadata and need_metadata:
                    meta = _fetch_metadata(session, url, config, logger, cache, budget)

                job = _build_job(url, text, meta, channel, config)
                if job is not None:
                    jobs.append(job)
                time.sleep(max(0.0, float(config.whatsapp.request_delay_seconds)))
    finally:
        session.close()
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass

    deduped: dict[str, Job] = {}
    for job in jobs:
        existing = deduped.get(job.id)
        # The same link can appear in both the post body and a link-preview card;
        # keep the copy with the richest text so the matcher sees the full post.
        if existing is None or len(job.description) > len(existing.description):
            deduped[job.id] = job
    result = list(deduped.values())
    logger.info(
        "WhatsApp: normalized %d job(s) from %d channel(s)", len(result), len(channels)
    )
    return result

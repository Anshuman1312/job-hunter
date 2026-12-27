"""Public job feeds for Y Combinator (Work at a Startup) and Wellfound.

Both sites render their listings with JavaScript, but each one embeds the same
JSON payload on the server-rendered page (or exposes the JSON endpoint used by
its own front-end).  We read those payloads directly so no browser is needed.

* YC:      ``/jobs/search?q=...`` returns compact JSON; each job detail page
           carries ``data-page`` JSON with experience and the description.
* Wellfound: ``/role/r/<role>`` embeds an Apollo cache in ``__NEXT_DATA__``
           that already contains experience, remote flags and descriptions.

The functions below only fetch and normalise data.  Filtering stays in
``matcher.py`` so every source follows exactly the same rules.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Iterable

from bs4 import BeautifulSoup
from curl_cffi import requests as http

from config_loader import AppConfig
from models import Job
from utils import job_id_for, normalize_url, safe_str, strip_html

YC_BASE = "https://www.workatastartup.com"
YC_SEARCH = f"{YC_BASE}/jobs/search"
WELLFOUND_BASE = "https://wellfound.com"
CUTSHORT_BASE = "https://cutshort.io"
FOUNDIT_API = "https://www.foundit.in/middleware/jobsearch"

# Only fetch YC detail pages for titles that could plausibly match.  This keeps
# a run to a few dozen requests instead of hundreds.
_YC_TITLE_HINTS = (
    "python",
    "data engineer",
    "analytics engineer",
    "data platform",
    "data infrastructure",
    "data systems",
    "big data",
    "etl",
    "backend",
    "back end",
    "back-end",
    "software engineer",
    "platform engineer",
    "api engineer",
    "database",
    "django",
    "fastapi",
    "full stack",
    "fullstack",
    "full-stack",
)

_YC_TITLE_BLOCKERS = (
    "intern",
    "internship",
    "trainee",
    "fresher",
    "sales",
    "account executive",
    "recruiter",
    "designer",
    "marketing",
    "customer success",
    "support engineer",
    "solutions engineer",
    "engineering manager",
    "product manager",
)

_WELLFOUND_ROLE_ALIASES = {
    "python developer": "python-developer",
    "python engineer": "python-developer",
    "data engineer": "data-engineer",
    "backend engineer": "backend-engineer",
    "backend developer": "backend-engineer",
    "software engineer": "software-engineer",
}


def _session() -> http.Session:
    session = http.Session(impersonate="chrome")
    return session


def _get(
    session: http.Session,
    url: str,
    config: AppConfig,
    logger: logging.Logger,
    *,
    expect_json: bool = False,
    headers: dict[str, str] | None = None,
) -> Any | None:
    attempts = max(1, int(config.boards.max_retries) + 1)
    for attempt in range(1, attempts + 1):
        try:
            request_headers = {"Accept-Language": "en-US,en;q=0.9"}
            if headers:
                request_headers.update(headers)
            response = session.get(
                url,
                timeout=max(10, int(config.boards.timeout_seconds)),
                headers=request_headers,
            )
            if response.status_code != 200:
                logger.warning(
                    "Board request %s returned HTTP %s (attempt %d/%d)",
                    url,
                    response.status_code,
                    attempt,
                    attempts,
                )
            elif expect_json:
                return response.json()
            else:
                return response.text
        except Exception as exc:  # network errors, JSON errors, Cloudflare
            logger.warning(
                "Board request failed %s: %s: %s (attempt %d/%d)",
                url,
                type(exc).__name__,
                exc,
                attempt,
                attempts,
            )
        if attempt < attempts:
            time.sleep(2.0 * attempt)
    return None


# --------------------------------------------------------------------------- #
# Y Combinator - Work at a Startup
# --------------------------------------------------------------------------- #
def _yc_title_is_candidate(title: str) -> bool:
    text = title.lower()
    if any(blocker in text for blocker in _YC_TITLE_BLOCKERS):
        return False
    return any(hint in text for hint in _YC_TITLE_HINTS)


def _yc_location_is_candidate(location: str, config: AppConfig) -> bool:
    text = location.lower()
    if "remote" in text:
        if any(term in text for term in config.filters.remote_blocklist):
            # "Remote (India)" and "Remote - Worldwide" stay eligible.
            return any(term in text for term in ("india", "asia", "worldwide", "global", "anywhere"))
        return True
    return "india" in text or any(city in text for city in config.filters.allowed_cities)


def _yc_detail(session: http.Session, job_id: str, config: AppConfig, logger: logging.Logger) -> dict[str, Any]:
    html = _get(session, f"{YC_BASE}/jobs/{job_id}", config, logger)
    if not html:
        return {}
    soup = BeautifulSoup(html, "html.parser")
    holder = soup.find("div", attrs={"data-page": True})
    if holder is None:
        return {}
    try:
        page = json.loads(holder["data-page"])
    except (TypeError, ValueError):
        return {}
    job = page.get("props", {}).get("job")
    return job if isinstance(job, dict) else {}


def _yc_job(
    item: dict[str, Any],
    detail: dict[str, Any],
    search_term: str,
) -> Job:
    raw_id = safe_str(item.get("id") or detail.get("id"))
    job_url = f"{YC_BASE}/jobs/{raw_id}"
    title = safe_str(detail.get("title") or item.get("title"))
    company = safe_str(item.get("companyName")) or "YC startup"
    location = safe_str(detail.get("location") or item.get("location"))

    description_parts = [
        strip_html(safe_str(detail.get("descriptionHtml"))),
        strip_html(safe_str(detail.get("interviewProcessHtml"))),
    ]
    description = "\n".join(part for part in description_parts if part)
    if not description:
        description = safe_str(item.get("companyOneLiner"))

    salary = safe_str(detail.get("salaryRange") or item.get("salary"))
    if salary:
        description = f"Salary: {salary}\n{description}"

    skills_value = detail.get("skills")
    if isinstance(skills_value, (list, tuple, set)):
        skills = ", ".join(safe_str(skill) for skill in skills_value)
    else:
        skills = safe_str(skills_value)

    experience = safe_str(detail.get("minExperience"))
    role_type = safe_str(item.get("roleType"))
    if role_type:
        skills = f"{role_type}, {skills}" if skills else role_type

    return Job(
        id=job_id_for("yc", raw_id, job_url),
        title=title,
        company=company,
        location=location,
        is_remote="remote" in location.lower() or "remote" in title.lower(),
        job_url=normalize_url(job_url),
        description=description,
        is_easy_apply=False,
        site="yc",
        job_type=safe_str(detail.get("jobType") or item.get("jobType")) or None,
        experience_range=experience or None,
        skills=skills,
        search_query=search_term,
    )


def fetch_yc_jobs(
    search_terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Search Work at a Startup and enrich the best candidates with details."""

    session = _session()
    terms = [term.strip() for term in search_terms if term.strip()]
    if not terms:
        return []

    candidates: dict[str, tuple[dict[str, Any], str]] = {}
    try:
        for term in terms:
            url = f"{YC_SEARCH}?q={urllib.parse.quote(term)}"
            payload = _get(session, url, config, logger, expect_json=True)
            rows = (payload or {}).get("jobs") if isinstance(payload, dict) else None
            if not rows:
                logger.warning("YC search returned no jobs for %r", term)
                continue
            added = 0
            for item in rows:
                if not isinstance(item, dict):
                    continue
                title = safe_str(item.get("title"))
                location = safe_str(item.get("location"))
                if not title or not _yc_title_is_candidate(title):
                    continue
                if not _yc_location_is_candidate(location, config):
                    continue
                raw_id = safe_str(item.get("id"))
                if raw_id and raw_id not in candidates:
                    candidates[raw_id] = (item, term)
                    added += 1
            logger.info("YC search %r: %d new candidates", term, added)
            time.sleep(config.boards.page_delay_seconds)
    finally:
        session.close()

    if not candidates:
        return []

    selected = list(candidates.items())[: max(0, int(config.boards.yc_max_details))]
    logger.info(
        "YC: fetching details for %d of %d candidates", len(selected), len(candidates)
    )

    session = _session()
    jobs: list[Job] = []
    try:
        for index, (raw_id, (item, term)) in enumerate(selected, start=1):
            detail = _yc_detail(session, raw_id, config, logger)
            job = _yc_job(item, detail, term)
            if job.title and job.job_url:
                jobs.append(job)
            if index < len(selected):
                time.sleep(max(0.0, float(config.boards.detail_delay_seconds)))
    finally:
        session.close()

    logger.info("YC: normalized %d jobs", len(jobs))
    return jobs


# --------------------------------------------------------------------------- #
# Wellfound
# --------------------------------------------------------------------------- #
def _wellfound_slug(role: str) -> str:
    text = role.strip().lower()
    if text.startswith("http"):
        return text.rstrip("/").rsplit("/", 1)[-1]
    return _WELLFOUND_ROLE_ALIASES.get(text, text.replace(" ", "-"))


def _wellfound_location(job: dict[str, Any]) -> str:
    names = [safe_str(name) for name in (job.get("locationNames") or []) if safe_str(name)]
    accepted = [
        safe_str(name)
        for name in (job.get("acceptedRemoteLocationNames") or [])
        if safe_str(name)
    ]
    location = ", ".join(names)
    if job.get("remote"):
        if accepted:
            remote_note = "Remote - " + ", ".join(accepted)
        else:
            remote_note = "Remote"
        location = f"{location} ({remote_note})" if location else remote_note
    return location


def _wellfound_experience(job: dict[str, Any]) -> str | None:
    minimum = job.get("yearsExperienceMin")
    maximum = job.get("yearsExperienceMax")
    try:
        low = int(minimum) if minimum is not None else None
    except (TypeError, ValueError):
        low = None
    try:
        high = int(maximum) if maximum is not None else None
    except (TypeError, ValueError):
        high = None
    if low is not None and high is not None:
        return f"{low}-{high} years"
    if low is not None:
        return f"{low}+ years"
    return None


def _wellfound_page(
    session: http.Session,
    role_slug: str,
    page: int,
    config: AppConfig,
    logger: logging.Logger,
) -> tuple[list[Job], int]:
    url = f"{WELLFOUND_BASE}/role/r/{role_slug}"
    if page > 1:
        url = f"{url}?page={page}"

    html = _get(session, url, config, logger)
    if not html:
        return [], 0

    soup = BeautifulSoup(html, "html.parser")
    holder = soup.find("script", id="__NEXT_DATA__")
    if holder is None or not holder.string:
        logger.warning("Wellfound page has no __NEXT_DATA__: %s", url)
        return [], 0

    try:
        payload = json.loads(holder.string)
    except ValueError:
        logger.warning("Wellfound returned invalid JSON: %s", url)
        return [], 0

    page_props = payload.get("props", {}).get("pageProps", {})
    cache = page_props.get("apolloState", {}).get("data", {})
    if not isinstance(cache, dict):
        return [], 0

    startups: dict[str, dict[str, Any]] = {}
    company_by_job: dict[str, str] = {}
    for key, value in cache.items():
        if not key.startswith("StartupResult:") or not isinstance(value, dict):
            continue
        startups[key] = value
        company_name = safe_str(value.get("name")) or "Wellfound startup"
        for ref in value.get("highlightedJobListings") or []:
            if isinstance(ref, dict) and ref.get("__ref"):
                company_by_job[str(ref["__ref"]).split(":", 1)[-1]] = company_name

    jobs: list[Job] = []
    page_count = 0
    for key, value in cache.items():
        if not key.startswith("JobListingSearchResult:") or not isinstance(value, dict):
            continue
        raw_id = safe_str(value.get("id")) or key.split(":", 1)[-1]
        title = safe_str(value.get("title"))
        if not title:
            continue
        slug = safe_str(value.get("slug"))
        job_url = f"{WELLFOUND_BASE}/jobs/{raw_id}"
        if slug:
            job_url = f"{job_url}-{slug}"
        location = _wellfound_location(value)
        description = safe_str(value.get("description"))
        compensation = safe_str(value.get("compensation"))
        if compensation:
            description = f"Compensation: {compensation}\n{description}"

        jobs.append(
            Job(
                id=job_id_for("wellfound", raw_id, job_url),
                title=title,
                company=company_by_job.get(raw_id, "Wellfound startup"),
                location=location,
                is_remote=bool(value.get("remote"))
                or "remote" in location.lower(),
                job_url=normalize_url(job_url),
                description=description,
                is_easy_apply=False,
                site="wellfound",
                job_type=safe_str(value.get("jobType")) or None,
                experience_range=_wellfound_experience(value),
                skills=safe_str(value.get("primaryRoleTitle")),
                search_query=role_slug,
            )
        )

    # The page-count field lives inside the SEO search result object.
    root = cache.get("ROOT_QUERY")
    if isinstance(root, dict):
        talent = root.get("talent")
        if isinstance(talent, dict):
            for key, value in talent.items():
                if key.startswith("seoLanding") and isinstance(value, dict):
                    try:
                        page_count = max(page_count, int(value.get("pageCount") or 0))
                    except (TypeError, ValueError):
                        pass
    return jobs, page_count


# --------------------------------------------------------------------------- #
# Foundit (free-to-candidate portal with many staffing-consultancy listings)
# --------------------------------------------------------------------------- #
def _foundit_experience(row: dict[str, Any]) -> str | None:
    def years(value: Any) -> str | None:
        if isinstance(value, dict):
            value = value.get("years")
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return str(int(number)) if number.is_integer() else f"{number:.1f}"

    low = years(row.get("minimumExperience"))
    high = years(row.get("maximumExperience"))
    if low and high and low != high:
        return f"{low}-{high} years"
    if low:
        return f"{low}+ years"
    return None


def _foundit_location(value: str) -> str:
    text = " ".join(value.split())
    if text.lower().startswith("india"):
        text = text[5:].lstrip(", ").strip()
    if not text:
        return "India"
    if text.lower().endswith("india"):
        return text
    return f"{text}, India"


def _foundit_job(row: dict[str, Any], term: str) -> Job | None:
    raw_id = safe_str(row.get("jobId")) or safe_str(row.get("id"))
    path = safe_str(row.get("jdUrl")) or safe_str(row.get("seoJdUrl"))
    title = safe_str(row.get("title"))
    if not raw_id or not path or not title:
        return None

    url = path if path.startswith("http") else f"https://www.foundit.in{path}"
    location = _foundit_location(safe_str(row.get("locations")))
    company = safe_str(row.get("companyName")) or "Foundit company"
    skills = safe_str(row.get("skills"))
    experience = _foundit_experience(row)

    description_parts = []
    if experience:
        description_parts.append(f"Experience: {experience}")
    if skills:
        description_parts.append(f"Skills: {skills}")
    employment = row.get("employmentTypes")
    if isinstance(employment, list) and employment:
        description_parts.append(
            "Employment: " + ", ".join(safe_str(item) for item in employment)
        )

    posted = safe_str(row.get("postedBy"))
    created = row.get("createdAt")
    if not posted and isinstance(created, (int, float)):
        try:
            posted = datetime.fromtimestamp(created / 1000).date().isoformat()
        except (OSError, ValueError):
            posted = ""

    return Job(
        id=job_id_for("foundit", raw_id, url),
        title=title,
        company=company,
        location=location,
        is_remote="remote" in f"{title} {location}".lower(),
        job_url=normalize_url(url),
        description="\n".join(description_parts),
        site="foundit",
        experience_range=experience,
        skills=skills,
        date_posted=posted or None,
        search_query=term,
    )


def fetch_foundit_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Read Foundit's public search JSON (no login, free for candidates)."""

    session = _session()
    jobs: list[Job] = []
    seen_terms: list[str] = []
    for term in terms:
        cleaned = term.strip()
        if cleaned and cleaned.lower() not in {item.lower() for item in seen_terms}:
            seen_terms.append(cleaned)

    try:
        for term in seen_terms:
            params = urllib.parse.urlencode(
                {
                    "query": term,
                    "locations": "India",
                    "limit": min(60, max(10, int(config.boards.foundit_page_size))),
                    "start": 0,
                }
            )
            payload = _get(
                session,
                f"{FOUNDIT_API}?{params}",
                config,
                logger,
                expect_json=True,
                headers={
                    "Accept": "application/json",
                    "Referer": "https://www.foundit.in/srp/results",
                },
            )
            rows = (
                (payload or {}).get("jobSearchResponse", {}).get("data")
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(rows, list):
                logger.warning("Foundit: no rows for %r", term)
                continue
            kept = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                job = _foundit_job(row, term)
                if job is not None:
                    jobs.append(job)
                    kept += 1
            logger.info("Foundit %r: %d jobs", term, kept)
            time.sleep(max(0.0, float(config.boards.page_delay_seconds)))
    finally:
        session.close()

    by_id: dict[str, Job] = {}
    for job in jobs:
        by_id.setdefault(job.id, job)
    result = list(by_id.values())
    logger.info("Foundit: normalized %d jobs", len(result))
    return result


# --------------------------------------------------------------------------- #
# Cutshort (India)
# --------------------------------------------------------------------------- #
def _cutshort_number(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}"


def _cutshort_experience(job: dict[str, Any]) -> str | None:
    exp = job.get("expRange")
    if not isinstance(exp, dict):
        return None
    low = _cutshort_number(exp.get("minVanity") or exp.get("min"))
    high = _cutshort_number(exp.get("maxVanity") or exp.get("max"))
    if low and high and low != high:
        return f"{low}-{high} years"
    if low:
        return f"{low}+ years"
    return None


def _cutshort_location(job: dict[str, Any]) -> tuple[str, bool]:
    names = [safe_str(name) for name in (job.get("locations") or []) if safe_str(name)]
    remote_type = safe_str(job.get("remoteType")).lower()
    is_remote = "remote" in remote_type and remote_type != "remote_not_okay"
    location = ", ".join(names)
    if is_remote:
        location = f"{location} (Remote)" if location else "Remote"
    return location or "India", is_remote


def _cutshort_job(job: dict[str, Any], role_slug: str) -> Job | None:
    raw_id = safe_str(job.get("_id"))
    job_url = safe_str(job.get("publicUrl"))
    title = safe_str(job.get("headline"))
    if not raw_id or not job_url or not title:
        return None

    company_id = job.get("companyId") if isinstance(job.get("companyId"), dict) else {}
    company_details = (
        job.get("companyDetails") if isinstance(job.get("companyDetails"), dict) else {}
    )
    company = safe_str(company_id.get("name")) or safe_str(company_details.get("name"))
    location, is_remote = _cutshort_location(job)

    description = strip_html(safe_str(job.get("sanitizedComment")))
    salary = safe_str(job.get("salaryRangeText"))
    if salary:
        description = f"Salary: {salary}\n{description}"

    skills_value = job.get("allSkills")
    if isinstance(skills_value, (list, tuple, set)):
        skills = ", ".join(safe_str(skill) for skill in skills_value)
    else:
        skills = safe_str(skills_value)

    role_types = job.get("roleTypes")
    job_type = (
        ", ".join(safe_str(item) for item in role_types)
        if isinstance(role_types, list)
        else safe_str(role_types)
    )

    return Job(
        id=job_id_for("cutshort", raw_id, job_url),
        title=title,
        company=company or "Cutshort company",
        location=location,
        is_remote=is_remote,
        job_url=normalize_url(job_url),
        description=description,
        is_easy_apply=False,
        site="cutshort",
        job_type=job_type or None,
        experience_range=_cutshort_experience(job),
        skills=skills,
        search_query=role_slug,
    )


def _cutshort_page(
    session: http.Session,
    role_slug: str,
    page: int,
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    url = f"{CUTSHORT_BASE}/jobs/{role_slug}"
    if page > 1:
        url = f"{url}?page={page}"

    html = _get(session, url, config, logger)
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    holder = soup.find("script", id="__NEXT_DATA__")
    if holder is None or not holder.string:
        logger.warning("Cutshort page has no __NEXT_DATA__: %s", url)
        return []
    try:
        payload = json.loads(holder.string)
    except ValueError:
        return []

    page_props = payload.get("props", {}).get("pageProps", {})
    queries = page_props.get("dehydratedState", {}).get("queries", [])
    page_data: dict[str, Any] = {}
    for query in queries:
        key = query.get("queryKey")
        if isinstance(key, list) and key and key[0] == "jobListData":
            data = query.get("state", {}).get("data", {}).get("data", {})
            if isinstance(data, dict):
                page_data = data.get("pageData") or {}
            break
    rows = page_data.get("jobs") if isinstance(page_data, dict) else None
    if not isinstance(rows, list):
        return []

    jobs: list[Job] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        job = _cutshort_job(row, role_slug)
        if job is not None:
            jobs.append(job)
    return jobs


def fetch_cutshort_jobs(
    roles: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Read Cutshort's role pages (India-focused, no login required)."""

    session = _session()
    jobs: list[Job] = []
    slugs: list[str] = []
    for role in roles:
        slug = role.strip().lower().strip("/")
        if slug.startswith("http"):
            slug = slug.rstrip("/").rsplit("/", 1)[-1]
        if slug and slug not in slugs:
            slugs.append(slug)

    try:
        for slug in slugs:
            for page in range(1, max(1, int(config.boards.cutshort_pages)) + 1):
                page_jobs = _cutshort_page(session, slug, page, config, logger)
                logger.info("Cutshort %s page %d: %d jobs", slug, page, len(page_jobs))
                jobs.extend(page_jobs)
                if not page_jobs or len(jobs) >= config.boards.cutshort_max_jobs:
                    break
                time.sleep(max(0.0, float(config.boards.page_delay_seconds)))
            if len(jobs) >= config.boards.cutshort_max_jobs:
                logger.info(
                    "Cutshort: reached max_jobs=%d", config.boards.cutshort_max_jobs
                )
                break
    finally:
        session.close()

    by_id: dict[str, Job] = {}
    for job in jobs:
        by_id.setdefault(job.id, job)
    result = list(by_id.values())[: config.boards.cutshort_max_jobs]
    logger.info("Cutshort: normalized %d jobs", len(result))
    return result


def fetch_wellfound_jobs(
    roles: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    session = _session()
    jobs: list[Job] = []
    seen: set[str] = set()
    try:
        for role in roles:
            slug = _wellfound_slug(role)
            if not slug or slug in seen:
                continue
            seen.add(slug)
            max_pages = max(1, int(config.boards.wellfound_pages))
            for page in range(1, max_pages + 1):
                page_jobs, page_count = _wellfound_page(
                    session, slug, page, config, logger
                )
                jobs.extend(page_jobs)
                logger.info(
                    "Wellfound %s page %d: %d jobs (pageCount=%s)",
                    slug,
                    page,
                    len(page_jobs),
                    page_count or "?",
                )
                if not page_jobs or (page_count and page >= page_count):
                    break
                time.sleep(max(0.0, float(config.boards.page_delay_seconds)))
                if len(jobs) >= config.boards.wellfound_max_jobs:
                    break
            if len(jobs) >= config.boards.wellfound_max_jobs:
                logger.info(
                    "Wellfound: reached max_jobs=%d", config.boards.wellfound_max_jobs
                )
                break
    finally:
        session.close()

    by_id: dict[str, Job] = {}
    for job in jobs:
        by_id.setdefault(job.id, job)
    result = list(by_id.values())[: config.boards.wellfound_max_jobs]
    logger.info("Wellfound: normalized %d jobs", len(result))
    return result

# --------------------------------------------------------------------------- #
# RemoteOK (public JSON API)
# --------------------------------------------------------------------------- #
REMOTEOK_API = "https://remoteok.com/api"
REMOTIVE_API = "https://remotive.com/api/remote-jobs"
WWR_RSS = {
    "backend": "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "fullstack": "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "all-programming": "https://weworkremotely.com/categories/remote-programming-jobs.rss",
}
ARC_BASE = "https://arc.dev"
INSTAHYRE_API = "https://www.instahyre.com/api/v1/job_search"
PEERLIST_JOBS = "https://peerlist.io/jobs"
UNSTOP_API = "https://unstop.com/api/public/opportunity/search-result"


def _parse_iso_date(value: Any) -> str | None:
    from utils import parse_posted_at

    dt = parse_posted_at(value)
    if dt is None:
        return None
    return dt.isoformat()


def _term_match(text: str, terms: list[str]) -> bool:
    hay = (text or "").lower()
    if not terms:
        return True
    return any(term.lower() in hay for term in terms)


def fetch_remoteok_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Fetch remote jobs from RemoteOK public API."""

    session = _session()
    wanted = [t.strip().lower() for t in terms if t.strip()]
    jobs: list[Job] = []
    try:
        payload = _get(
            session,
            REMOTEOK_API,
            config,
            logger,
            expect_json=True,
            headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        rows = payload if isinstance(payload, list) else []
        for row in rows:
            if not isinstance(row, dict) or not row.get("id") or not row.get("position"):
                continue
            title = safe_str(row.get("position"))
            company = safe_str(row.get("company")) or "RemoteOK company"
            tags = row.get("tags") or []
            skills = ", ".join(safe_str(t) for t in tags) if isinstance(tags, list) else safe_str(tags)
            text_blob = f"{title} {company} {skills} {safe_str(row.get('description'))}"
            if wanted and not _term_match(text_blob, wanted):
                continue
            url = safe_str(row.get("url")) or safe_str(row.get("apply_url"))
            if not url:
                continue
            location = safe_str(row.get("location")) or "Remote"
            jobs.append(
                Job(
                    id=job_id_for("remoteok", row.get("id"), url),
                    title=title,
                    company=company,
                    location=location,
                    is_remote=True,
                    job_url=normalize_url(url),
                    job_url_direct=normalize_url(safe_str(row.get("apply_url"))) or None,
                    description=strip_html(safe_str(row.get("description"))),
                    site="remoteok",
                    date_posted=_parse_iso_date(row.get("date") or row.get("epoch")),
                    skills=skills,
                    search_query="remoteok",
                )
            )
    finally:
        session.close()
    logger.info("RemoteOK: %d jobs after term filter", len(jobs))
    return jobs


def fetch_remotive_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Fetch remote jobs from Remotive public API."""

    session = _session()
    wanted = [t.strip() for t in terms if t.strip()] or ["python"]
    jobs: list[Job] = []
    seen: set[str] = set()
    try:
        for term in wanted[:8]:
            url = f"{REMOTIVE_API}?search={urllib.parse.quote(term)}&limit=100"
            payload = _get(session, url, config, logger, expect_json=True, headers={"Accept": "application/json"})
            rows = (payload or {}).get("jobs") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_id = safe_str(row.get("id"))
                if not raw_id or raw_id in seen:
                    continue
                seen.add(raw_id)
                title = safe_str(row.get("title"))
                company = safe_str(row.get("company_name")) or "Remotive company"
                job_url = safe_str(row.get("url"))
                if not title or not job_url:
                    continue
                tags = row.get("tags") or []
                skills = ", ".join(safe_str(t) for t in tags) if isinstance(tags, list) else safe_str(tags)
                jobs.append(
                    Job(
                        id=job_id_for("remotive", raw_id, job_url),
                        title=title,
                        company=company,
                        location=safe_str(row.get("candidate_required_location")) or "Remote",
                        is_remote=True,
                        job_url=normalize_url(job_url),
                        description=strip_html(safe_str(row.get("description"))),
                        site="remotive",
                        date_posted=_parse_iso_date(row.get("publication_date")),
                        job_type=safe_str(row.get("job_type")) or None,
                        skills=skills,
                        search_query=term,
                    )
                )
            time.sleep(max(0.0, float(config.boards.page_delay_seconds)))
    finally:
        session.close()
    logger.info("Remotive: %d jobs", len(jobs))
    return jobs


def fetch_weworkremotely_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Fetch remote jobs from WeWorkRemotely RSS feeds."""

    session = _session()
    wanted = [t.strip().lower() for t in terms if t.strip()]
    jobs: list[Job] = []
    seen: set[str] = set()
    try:
        for name, feed_url in WWR_RSS.items():
            xml_text = _get(session, feed_url, config, logger, headers={"Accept": "application/rss+xml,application/xml"})
            if not isinstance(xml_text, str) or "<item>" not in xml_text:
                logger.warning("WWR feed %s returned no items", name)
                continue
            try:
                root = ET.fromstring(xml_text)
            except Exception:
                # Some feeds have bad entities; do a rough fallback.
                root = None
            items = root.iter("item") if root is not None else []
            for item in items:
                title_raw = safe_str(item.findtext("title"))
                link = safe_str(item.findtext("link"))
                if not title_raw or not link or link in seen:
                    continue
                # Title is usually "Company: Role"
                if ":" in title_raw:
                    company, title = [p.strip() for p in title_raw.split(":", 1)]
                else:
                    company, title = "WWR company", title_raw
                description = strip_html(safe_str(item.findtext("description")))
                region = safe_str(item.findtext("region")) or safe_str(item.findtext("{http://www.w3.org/2005/Atom}region"))
                country = safe_str(item.findtext("country"))
                location = ", ".join([p for p in [region, country] if p]) or "Remote"
                text_blob = f"{title} {company} {description} {location}"
                if wanted and not _term_match(text_blob, wanted):
                    continue
                seen.add(link)
                jobs.append(
                    Job(
                        id=job_id_for("weworkremotely", None, link),
                        title=title or title_raw,
                        company=company or "WWR company",
                        location=location,
                        is_remote=True,
                        job_url=normalize_url(link),
                        description=description,
                        site="weworkremotely",
                        date_posted=_parse_iso_date(item.findtext("pubDate")),
                        search_query=name,
                    )
                )
    finally:
        session.close()
    logger.info("WeWorkRemotely: %d jobs", len(jobs))
    return jobs

def fetch_instahyre_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Fetch India jobs from Instahyre public search API."""

    session = _session()
    wanted = [t.strip() for t in terms if t.strip()] or ["python"]
    jobs: list[Job] = []
    seen: set[str] = set()
    try:
        for term in wanted[:8]:
            offset = 0
            count = 20
            fetched = 0
            while fetched < 100:
                params = urllib.parse.urlencode(
                    {
                        "skills": term,
                        "job_type": 0,
                        "company_size": 0,
                        "is_work_from_home": 0,
                        "count": count,
                        "offset": offset,
                    }
                )
                payload = _get(
                    session,
                    f"{INSTAHYRE_API}?{params}",
                    config,
                    logger,
                    expect_json=True,
                    headers={"Accept": "application/json"},
                )
                rows = (payload or {}).get("objects") if isinstance(payload, dict) else None
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    raw_id = safe_str(row.get("id"))
                    if not raw_id or raw_id in seen:
                        continue
                    seen.add(raw_id)
                    title = safe_str(row.get("title"))
                    employer = row.get("employer") if isinstance(row.get("employer"), dict) else {}
                    company = safe_str(employer.get("company_name")) or "Instahyre company"
                    job_url = safe_str(row.get("public_url"))
                    if not title or not job_url:
                        continue
                    loc = safe_str(row.get("locations"))
                    jobs.append(
                        Job(
                            id=job_id_for("instahyre", raw_id, job_url),
                            title=title,
                            company=company,
                            location=loc or "India",
                            is_remote="remote" in loc.lower() or "work from home" in loc.lower(),
                            job_url=normalize_url(job_url),
                            description=strip_html(safe_str(row.get("description"))),
                            site="instahyre",
                            date_posted=_parse_iso_date(row.get("published_at") or row.get("created_at")),
                            skills=safe_str(row.get("keywords")),
                            search_query=term,
                        )
                    )
                fetched += len(rows)
                offset += count
                if len(rows) < count:
                    break
                time.sleep(max(0.0, float(config.boards.page_delay_seconds)))
    finally:
        session.close()
    logger.info("Instahyre: %d jobs", len(jobs))
    return jobs


def fetch_unstop_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Fetch jobs from Unstop public search API."""

    session = _session()
    wanted = [t.strip() for t in terms if t.strip()] or ["python"]
    jobs: list[Job] = []
    seen: set[str] = set()
    try:
        for term in wanted[:8]:
            for page in range(1, 4):
                params = urllib.parse.urlencode(
                    {
                        "opportunity": "jobs",
                        "per_page": 15,
                        "oppstatus": "open",
                        "searchTerm": term,
                        "page": page,
                    }
                )
                payload = _get(
                    session,
                    f"{UNSTOP_API}?{params}",
                    config,
                    logger,
                    expect_json=True,
                    headers={"Accept": "application/json"},
                )
                data = (payload or {}).get("data") if isinstance(payload, dict) else None
                rows = (data or {}).get("data") if isinstance(data, dict) else None
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    raw_id = safe_str(row.get("id"))
                    if not raw_id or raw_id in seen:
                        continue
                    seen.add(raw_id)
                    title = safe_str(row.get("title"))
                    org = row.get("organisation") if isinstance(row.get("organisation"), dict) else {}
                    company = safe_str(org.get("name")) or "Unstop company"
                    seo_url = safe_str(row.get("seo_url"))
                    job_url = seo_url if seo_url.startswith("http") else (f"https://unstop.com/{safe_str(row.get('public_url'))}" if row.get("public_url") else "")
                    if not title or not job_url:
                        continue
                    # locations can be messy; keep simple
                    location = "India"
                    details = row.get("details") if isinstance(row.get("details"), dict) else {}
                    locs = details.get("locations")
                    if isinstance(locs, list) and locs:
                        names = [safe_str((x or {}).get('name') if isinstance(x, dict) else x) for x in locs]
                        names = [n for n in names if n]
                        if names:
                            location = ", ".join(names[:3])
                    jobs.append(
                        Job(
                            id=job_id_for("unstop", raw_id, job_url),
                            title=title,
                            company=company,
                            location=location,
                            is_remote="remote" in f"{title} {location}".lower(),
                            job_url=normalize_url(job_url),
                            description=strip_html(safe_str(row.get("details") if isinstance(row.get("details"), str) else "")),
                            site="unstop",
                            date_posted=None,
                            search_query=term,
                        )
                    )
                time.sleep(max(0.0, float(config.boards.page_delay_seconds)))
    finally:
        session.close()
    logger.info("Unstop: %d jobs", len(jobs))
    return jobs


def fetch_peerlist_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Fetch jobs from Peerlist jobs page (__NEXT_DATA__)."""

    session = _session()
    wanted = [t.strip().lower() for t in terms if t.strip()]
    jobs: list[Job] = []
    try:
        html_text = _get(session, PEERLIST_JOBS, config, logger, headers={"Accept": "text/html"})
        if not html_text:
            return []
        soup = BeautifulSoup(html_text, "html.parser")
        holder = soup.find("script", id="__NEXT_DATA__")
        if not holder or not holder.string:
            return []
        payload = json.loads(holder.string)
        pp = payload.get("props", {}).get("pageProps", {})
        jobs_data = pp.get("jobsData") or {}
        rows = jobs_data.get("jobs") or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = safe_str(row.get("jobTitle"))
            company_obj = row.get("company") if isinstance(row.get("company"), dict) else {}
            company = safe_str(company_obj.get("name")) or "Peerlist company"
            handle = safe_str(company_obj.get("profileHandle"))
            jid = safe_str(row.get("jobId"))
            if not title or not jid:
                continue
            # URL pattern is not stable in payload; use a safe fallback.
            # Peerlist public URL includes a title slug; without it we link to company careers page.
            if handle:
                slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
                job_url = f"https://peerlist.io/company/{handle}/careers/{slug}/{jid.lower()}"
            else:
                job_url = f"https://peerlist.io/jobs"
            location_parts = row.get("location") if isinstance(row.get("location"), list) else []
            loc_names = []
            for loc in location_parts:
                if isinstance(loc, dict):
                    city = safe_str(loc.get("city"))
                    country = safe_str(loc.get("country"))
                    name = ", ".join([p for p in [city, country] if p])
                    if name:
                        loc_names.append(name)
            location = "; ".join(loc_names) or safe_str(row.get("locationPreference")) or "Remote"
            skills_list = row.get("skills") if isinstance(row.get("skills"), list) else []
            skills = ", ".join(safe_str((s or {}).get("name") if isinstance(s, dict) else s) for s in skills_list if safe_str((s or {}).get("name") if isinstance(s, dict) else s))
            text_blob = f"{title} {company} {skills} {location}"
            if wanted and not _term_match(text_blob, wanted):
                continue
            exp = row.get("experience") if isinstance(row.get("experience"), dict) else {}
            miny = exp.get("min")
            maxy = exp.get("max")
            exp_range = None
            if miny is not None and maxy is not None:
                exp_range = f"{miny}-{maxy} years"
            jobs.append(
                Job(
                    id=job_id_for("peerlist", jid, job_url),
                    title=title,
                    company=company,
                    location=location,
                    is_remote="remote" in location.lower() or safe_str(row.get("locationPreference")).lower() == "remote",
                    job_url=normalize_url(job_url),
                    description="",
                    site="peerlist",
                    date_posted=_parse_iso_date(row.get("publishedAt")),
                    skills=skills,
                    experience_range=exp_range,
                    search_query="peerlist",
                )
            )
    finally:
        session.close()
    logger.info("Peerlist: %d jobs", len(jobs))
    return jobs

def fetch_arc_jobs(
    terms: Iterable[str],
    config: AppConfig,
    logger: logging.Logger,
) -> list[Job]:
    """Fetch remote jobs from Arc.dev (Next.js page data)."""

    session = _session()
    wanted = [t.strip().lower() for t in terms if t.strip()]
    jobs: list[Job] = []
    seen: set[str] = set()
    pages = [
        "https://arc.dev/remote-jobs/python",
        "https://arc.dev/remote-jobs/backend",
        "https://arc.dev/remote-jobs/django",
        "https://arc.dev/remote-jobs/data-engineer",
    ]
    try:
        for page_url in pages:
            html_text = _get(session, page_url, config, logger, headers={"Accept": "text/html"})
            if not html_text:
                continue
            soup = BeautifulSoup(html_text, "html.parser")
            holder = soup.find("script", id="__NEXT_DATA__")
            if not holder or not holder.string:
                continue
            try:
                payload = json.loads(holder.string)
            except Exception:
                continue
            pp = payload.get("props", {}).get("pageProps", {})
            for bucket_name in ("arcJobs", "externalJobs"):
                rows = pp.get(bucket_name) or []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    title = safe_str(row.get("title"))
                    company_obj = row.get("company") if isinstance(row.get("company"), dict) else {}
                    company = safe_str(company_obj.get("name")) or safe_str(row.get("companyName")) or "Arc company"
                    slug = safe_str(row.get("urlString"))
                    posted = row.get("postedAt")
                    if not title or not slug:
                        continue
                    job_url = f"https://arc.dev/remote-jobs/{slug}"
                    if job_url in seen:
                        continue
                    seen.add(job_url)
                    cats = row.get("categories") or []
                    skills = ", ".join(safe_str((c or {}).get("name") if isinstance(c, dict) else c) for c in cats)
                    text_blob = f"{title} {company} {skills}"
                    if wanted and not _term_match(text_blob, wanted):
                        continue
                    exp = safe_str(row.get("experienceLevel"))
                    jobs.append(
                        Job(
                            id=job_id_for("arc", slug, job_url),
                            title=title,
                            company=company,
                            location="Remote",
                            is_remote=True,
                            job_url=normalize_url(job_url),
                            description="",
                            site="arc",
                            date_posted=_parse_iso_date(posted),
                            skills=skills,
                            experience_range=exp or None,
                            search_query="arc",
                        )
                    )
            time.sleep(max(0.0, float(config.boards.page_delay_seconds)))
    finally:
        session.close()
    logger.info("Arc: %d jobs", len(jobs))
    return jobs




def fetch_remote_co_jobs(terms: Iterable[str], config: AppConfig, logger: logging.Logger) -> list[Job]:
    """Best-effort Remote.co fetch. Remote.co uses bot protection; returns [] when blocked."""
    session = _session()
    jobs: list[Job] = []
    try:
        html_text = _get(session, "https://remote.co/remote-jobs/developer/", config, logger, headers={"Accept":"text/html","User-Agent":"Mozilla/5.0"})
        if not html_text or "/job/" not in html_text:
            logger.warning("Remote.co: no parsable job listings (site may be bot-protected)")
            return []
        # Fallback parse if markup is present
        for m in re.finditer(r'href="(https://remote\.co/job/[^"]+)"[^>]*>(.*?)</a>', html_text, re.S|re.I):
            url = safe_str(m.group(1))
            title = strip_html(m.group(2))
            if not title or len(title) < 3:
                continue
            jobs.append(Job(
                id=job_id_for("remote_co", None, url),
                title=title,
                company="Remote.co listing",
                location="Remote",
                is_remote=True,
                job_url=normalize_url(url),
                site="remote_co",
                search_query="remote.co",
            ))
    finally:
        session.close()
    logger.info("Remote.co: %d jobs", len(jobs))
    return jobs


def fetch_hirist_jobs(terms: Iterable[str], config: AppConfig, logger: logging.Logger) -> list[Job]:
    """Best-effort Hirist fetch. Hirist renders jobs client-side; returns [] when unavailable."""
    session = _session()
    jobs: list[Job] = []
    wanted = [t.strip().lower() for t in terms if t.strip()]
    try:
        url = "https://www.hirist.tech/j/python-jobs?minexp=2&maxexp=4&loc=0"
        html_text = _get(session, url, config, logger, headers={"Accept":"text/html"})
        if not html_text:
            return []
        soup = BeautifulSoup(html_text, "html.parser")
        holder = soup.find("script", id="__NEXT_DATA__")
        if not holder or not holder.string:
            logger.warning("Hirist: no __NEXT_DATA__ payload found")
            return []
        payload = json.loads(holder.string)
        pp = payload.get("props", {}).get("pageProps", {})
        st = pp.get("initialState", {}) if isinstance(pp, dict) else {}
        rows = (((st.get("job") or {}).get("jobfeed")) or [])
        if not isinstance(rows, list):
            rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = safe_str(row.get("jobdesignation") or row.get("title"))
            company = safe_str(row.get("companyName") or row.get("company"))
            job_url = safe_str(row.get("jobUrl") or row.get("url") or row.get("jdUrl"))
            if job_url and job_url.startswith("/"):
                job_url = f"https://www.hirist.tech{job_url}"
            if not title or not job_url:
                continue
            text_blob = f"{title} {company} {safe_str(row.get('skills'))}"
            if wanted and not _term_match(text_blob, wanted):
                continue
            jobs.append(Job(
                id=job_id_for("hirist", row.get("jobId") or row.get("id"), job_url),
                title=title,
                company=company or "Hirist company",
                location=safe_str(row.get("location")) or "India",
                is_remote=False,
                job_url=normalize_url(job_url),
                description=strip_html(safe_str(row.get("jobDescription") or row.get("description"))),
                site="hirist",
                date_posted=_parse_iso_date(row.get("createdTime") or row.get("postedOn")),
                skills=safe_str(row.get("skills")),
                experience_range=safe_str(row.get("minExp")) or None,
                search_query="hirist",
            ))
        if not jobs:
            logger.warning("Hirist: page loaded but no jobs parsed (client-rendered feed)")
    finally:
        session.close()
    logger.info("Hirist: %d jobs", len(jobs))
    return jobs


def fetch_welcometothejungle_jobs(terms: Iterable[str], config: AppConfig, logger: logging.Logger) -> list[Job]:
    """Best-effort Welcome to the Jungle fetch. Public HTML is bot-protected; returns [] when blocked."""
    session = _session()
    jobs: list[Job] = []
    try:
        url = "https://www.welcometothejungle.com/en/jobs?query=python&page=1"
        html_text = _get(session, url, config, logger, headers={"Accept":"text/html","User-Agent":"Mozilla/5.0"})
        if not html_text or "__NEXT_DATA__" not in html_text:
            logger.warning("Welcome to the Jungle: blocked/unparseable (no public JSON payload found)")
            return []
        # If structure becomes available, parse here.
    finally:
        session.close()
    logger.info("Welcome to the Jungle: %d jobs", len(jobs))
    return jobs


def fetch_crossover_jobs(terms: Iterable[str], config: AppConfig, logger: logging.Logger) -> list[Job]:
    """Best-effort Crossover fetch. Crossover job listings are not exposed as a stable public JSON feed."""
    session = _session()
    jobs: list[Job] = []
    try:
        payload = _get(session, "https://www.crossover.com/api/jobs", config, logger, expect_json=True, headers={"Accept":"application/json"})
        rows = payload if isinstance(payload, list) else (payload.get("jobs") if isinstance(payload, dict) else None)
        if not isinstance(rows, list):
            logger.warning("Crossover: no public JSON job list available")
            return []
        wanted = [t.strip().lower() for t in terms if t.strip()]
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = safe_str(row.get("title") or row.get("name"))
            company = safe_str(row.get("companyName") or row.get("company")) or "Crossover"
            job_url = safe_str(row.get("url") or row.get("applyUrl"))
            if not title or not job_url:
                continue
            text_blob = f"{title} {company} {safe_str(row.get('description'))}"
            if wanted and not _term_match(text_blob, wanted):
                continue
            jobs.append(Job(
                id=job_id_for("crossover", row.get("id"), job_url),
                title=title,
                company=company,
                location="Remote",
                is_remote=True,
                job_url=normalize_url(job_url),
                description=strip_html(safe_str(row.get("description"))),
                site="crossover",
                date_posted=_parse_iso_date(row.get("publishedDate") or row.get("postedAt")),
                search_query="crossover",
            ))
    finally:
        session.close()
    logger.info("Crossover: %d jobs", len(jobs))
    return jobs


def fetch_toptal_jobs(terms: Iterable[str], config: AppConfig, logger: logging.Logger) -> list[Job]:
    """Best-effort Toptal fetch. Toptal does not expose a public open-jobs feed for external scraping."""
    logger.warning("Toptal: no public job search feed available; skipping (use Toptal platform directly)")
    return []

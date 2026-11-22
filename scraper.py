#!/usr/bin/env python3
"""UNFPA vacancies -> clean RSS 2.0 feed for cinfoPoste.

Safety-first replacement for the previous scraper:
* Only genuine job-detail links inside single-vacancy cards are considered.
* A separate detail page is used to verify each position's actual title.
* Only OPEN international staff grades P1-P5, D1-D2 are retained.
* Consultancies, national posts, internships and navigation links are rejected.
* RSS is REBUILT from current verified jobs (never re-appends old bad items).
* If the source cannot be parsed reliably, keep the existing file unchanged.

Requires Selenium + Chrome/Chromium, as in the existing GitHub Actions setup.
The site layout may change: check GitHub Actions logs after the first run.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By

BASE_URL = "https://www.unfpa.org/jobs"
FEED_URL = "https://cinfoposte.github.io/unfpa-jobs/unfpa_jobs.xml"
RSS_FILE = Path(__file__).resolve().parent / "unfpa_jobs.xml"
MAX_PAGES = 15
MAX_INCLUDED = 100
PAGE_DELAY_SECONDS = 2
DETAIL_DELAY_SECONDS = 0.5
NEW_YORK = ZoneInfo("America/New_York")
GRADE_RE = re.compile(r"^(?:P\s*[-–]?\s*[1-5]|D\s*[-–]?\s*[12])$", re.I)
EXCLUDED_CONTRACT_RE = re.compile(r"\b(?:CONSULTANCY|CONSULTANT|INTERNSHIP|INTERN|FELLOWSHIP|FELLOW|SERVICE CONTRACT)\b", re.I)
BAD_TITLES = {"PAGINATION", "VIEW JOB", "VIEW", "APPLY", "NEXT", "PREVIOUS", "JOB SEARCH"}

# Run this JavaScript on the listing page. For each /jobs/<slug> link, take
# the SMALLEST ancestor that has this vacancy's Closing date, Location,
# Staff grade/level and Contract type, and NO links to another job. This
# avoids pairing a link from one vacancy with the grade of another.
EXTRACT_CARDS_JS = r"""
const base = new URL('https://www.unfpa.org/jobs');
function isDetail(raw) {
  try {
    const u = new URL(raw, location.href);
    if (!['www.unfpa.org','unfpa.org'].includes(u.hostname)) return false;
    if (!/^\/jobs\/[^/]+\/?$/i.test(u.pathname)) return false;
    const slug = u.pathname.split('/').filter(Boolean).pop().toLowerCase();
    if (['faqs','faq','job-contract-types','why-unfpa','pagination','page','search'].includes(slug)) return false;
    return true;
  } catch { return false; }
}
function canonical(raw) {
  const u = new URL(raw, location.href);
  return u.origin + u.pathname.replace(/\/$/, '');
}
function visible(el) {
  return !!(el.getClientRects().length) && getComputedStyle(el).visibility !== 'hidden';
}
const output = new Map();
for (const a of document.querySelectorAll('a[href]')) {
  if (!visible(a) || !isDetail(a.href)) continue;
  const target = canonical(a.href);
  let node = a.parentElement;
  for (let depth=0; depth<9 && node; depth++, node=node.parentElement) {
    const txt = (node.innerText || '').trim();
    if (!txt || txt.length > 2300) continue;
    if (!/Closing date/i.test(txt) || !/Staff grade\/level/i.test(txt) || !/Contract type/i.test(txt)) continue;
    const links = new Set([...node.querySelectorAll('a[href]')]
      .filter(n => isDetail(n.href)).map(n => canonical(n.href)));
    if (links.size !== 1 || !links.has(target)) continue;
    const titles = [...node.querySelectorAll('a[href]')]
      .filter(n => isDetail(n.href) && canonical(n.href)===target)
      .map(n => (n.innerText || '').trim())
      .filter(s => s.length>8 && !/^(View Job|Apply|Pagination)$/i.test(s));
    output.set(target, {url: target, card_text: txt, title_hint: titles[0] || ''});
    break;
  }
}
return [...output.values()];
"""


def normal(text: str) -> str:
    """Compact title/grade text without losing diacritics."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or "")).strip()


def label_value(card_text: str, label: str) -> str:
    """Read one value from a single UNFPA job card's visible label/value rows."""
    lines = [normal(s) for s in (card_text or "").splitlines() if normal(s)]
    norm_label = label.lower()
    for i, line in enumerate(lines):
        if line.rstrip(":").casefold() == norm_label:
            return lines[i + 1] if i + 1 < len(lines) else ""
        # Some screen layouts have label and value on one line.
        m = re.match(r"^" + re.escape(label) + r"\s*:\s*(.+)$", line, re.I)
        if m:
            return normal(m.group(1))
    return ""


def grade_code(raw: str) -> str:
    raw = normal(raw).replace("–", "-")
    if not GRADE_RE.fullmatch(raw):
        return ""
    return re.sub(r"[\s-]+", "", raw).upper()


def eligible(grade: str, contract: str, title: str = "") -> bool:
    """Never accept a P-grade consultancy or an internship."""
    if not grade_code(grade):
        return False
    if EXCLUDED_CONTRACT_RE.search(contract or ""):
        return False
    if re.search(r"\b(?:consultant|consultancy|internship|intern|fellowship)\b", title or "", re.I):
        return False
    return True


def closing_in_future(raw: str, now: datetime | None = None) -> bool:
    """Interpret source dates in the timezone printed by the UNFPA listing."""
    now = now or datetime.now(timezone.utc)
    raw = normal(raw)
    m = re.search(r"\b(\d{1,2}\s+[A-Za-z]+\s+\d{4})(?:\s+(\d{1,2}:\d{2}))?", raw)
    if not m:
        return False  # missing date: fail closed instead of publishing expired jobs
    try:
        stamp = m.group(1) + " " + (m.group(2) or "23:59")
        dt = datetime.strptime(stamp, "%d %B %Y %H:%M").replace(tzinfo=NEW_YORK)
        return dt > now.astimezone(NEW_YORK)
    except ValueError:
        return False


def valid_job_url(raw: str) -> bool:
    parts = urlsplit(raw or "")
    return (parts.scheme == "https" and parts.hostname in {"www.unfpa.org", "unfpa.org"}
            and bool(re.fullmatch(r"/jobs/[^/]+/?", parts.path, re.I))
            and parts.path.lower().rstrip("/") not in {"/jobs/pagination", "/jobs/faqs"})


def create_driver():
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1920,1080")
    opts.add_argument("--lang=en-US")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(55)
    return driver


def detail_title(driver, job_url: str) -> str:
    """Get the title of the INDIVIDUAL job page, never from another card."""
    driver.get(job_url)
    time.sleep(DETAIL_DELAY_SECONDS)
    page_title = normal(driver.title)
    # UNFPA pages normally use '<real vacancy title> | United Nations Population Fund'.
    page_title = re.split(r"\s+\|\s+(?:United Nations Population Fund|UNFPA)\b", page_title, maxsplit=1, flags=re.I)[0]
    generic = {"UNFPA", "JOBS", "JOB DESCRIPTION", "UNITED NATIONS POPULATION FUND", "PAGINATION"}
    if len(page_title) >= 9 and page_title.upper() not in generic:
        return page_title
    for el in driver.find_elements(By.CSS_SELECTOR, "h1, .page-title, h2"):
        text = normal(el.text)
        if len(text) >= 9 and text.upper() not in generic and "UNFPA" not in text.upper()[:8]:
            return text
    return ""  # reject if real title cannot be verified


def saved_pubdates() -> dict[tuple[str, str], str]:
    """Retain publication dates only for previously valid, matching titles."""
    result = {}
    if not RSS_FILE.exists():
        return result
    try:
        root = ET.parse(RSS_FILE).getroot()
        for item in root.findall("./channel/item"):
            title = normal(item.findtext("title") or "")
            url = normal(item.findtext("link") or "")
            when = normal(item.findtext("pubDate") or "")
            if title.upper() in BAD_TITLES or not valid_job_url(url):
                continue
            if when:
                try:
                    parsedate_to_datetime(when)
                    result[url, title] = when
                except (TypeError, ValueError):
                    pass
    except (ET.ParseError, OSError) as exc:
        print(f"[INFO] Ignoring old RSS pubDates: {exc}")
    return result


def numeric_guid(job_url: str) -> str:
    # Preserve original algorithm; stable IDs avoid duplicate import attempts.
    head = hashlib.md5(job_url.encode("utf-8")).hexdigest()[:16]
    return str(int(head, 16) % 10**16).zfill(16)


def rss_xml(jobs: list[dict]) -> bytes:
    atom = "http://www.w3.org/2005/Atom"
    ET.register_namespace("atom", atom)
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "UNFPA International Professional Vacancies (P/D only)"
    ET.SubElement(channel, "link").text = BASE_URL
    ET.SubElement(channel, "description").text = "Open UNFPA staff positions in grades P1-P5 and D1-D2; excludes consultancies, national and expired vacancies."
    ET.SubElement(channel, "language").text = "en"
    ET.SubElement(channel, "lastBuildDate").text = format_datetime(datetime.now(timezone.utc))
    ET.SubElement(channel, f"{{{atom}}}link", {"href": FEED_URL, "rel": "self", "type": "application/rss+xml"})
    old_dates = saved_pubdates()
    now_str = format_datetime(datetime.now(timezone.utc))
    for job in jobs:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = job["title"]
        ET.SubElement(item, "link").text = job["url"]
        ET.SubElement(item, "guid", isPermaLink="false").text = numeric_guid(job["url"])
        ET.SubElement(item, "pubDate").text = old_dates.get((job["url"], job["title"]), now_str)
        ET.SubElement(item, "description").text = (
            f"UNFPA vacancy: {job['title']}. Grade: {job['grade']}. "
            f"Duty station: {job['location']}. Contract: {job['contract']}. "
            f"Closing date: {job['closing']}. Full vacancy: {job['url']}"
        )
    data = ET.tostring(rss, encoding="utf-8", xml_declaration=True)
    ET.fromstring(data)
    return data


def collect_jobs():
    driver = create_driver()
    raw_cards = {}
    found_any = False
    missing_metadata = 0
    page_failures = 0
    try:
        zero_new_pages = 0
        for page in range(MAX_PAGES):
            url = BASE_URL if page == 0 else BASE_URL + "?" + urlencode({"page": page})
            driver.get(url)
            time.sleep(PAGE_DELAY_SECONDS)
            cards = driver.execute_script(EXTRACT_CARDS_JS) or []
            fresh = 0
            for card in cards:
                if not valid_job_url(card.get("url", "")):
                    continue
                found_any = True
                if card["url"] not in raw_cards:
                    raw_cards[card["url"]] = card
                    fresh += 1
            print(f"[LIST] page={page} candidate_cards={len(cards)} new={fresh} total={len(raw_cards)}")
            if fresh == 0:
                zero_new_pages += 1
            else:
                zero_new_pages = 0
            if zero_new_pages >= 2:
                break

        print(f"[LIST] unique single-vacancy cards={len(raw_cards)}")
        if not found_any:
            raise RuntimeError("No individual job cards found; listing layout may have changed")

        eligible_cards = []
        for card in raw_cards.values():
            txt = card.get("card_text", "")
            grade = label_value(txt, "Staff grade/level")
            contract = label_value(txt, "Contract type")
            location = label_value(txt, "Location")
            closing = label_value(txt, "Closing date")
            if not grade or not closing or not contract:
                missing_metadata += 1
                continue
            if not grade_code(grade):
                continue
            if not eligible(grade, contract, card.get("title_hint", "")):
                continue
            if not closing_in_future(closing):
                continue
            eligible_cards.append({
                "url": card["url"], "grade": grade_code(grade),
                "contract": contract, "location": location or "See vacancy",
                "closing": closing,
            })
        print(f"[FILTER] eligible cards={len(eligible_cards)} with missing metadata={missing_metadata}")
        if len(raw_cards) > 0 and missing_metadata == len(raw_cards):
            raise RuntimeError("No complete grade/date/contract metadata found; refusing to replace RSS")

        verified = []
        for card in eligible_cards[:MAX_INCLUDED]:
            try:
                title = detail_title(driver, card["url"])
            except Exception as exc:
                page_failures += 1
                print(f"[WARN] Detail fetch failed: {card['url']} ({type(exc).__name__})")
                continue
            if not title or title.upper() in BAD_TITLES:
                print(f"[WARN] Unverified title; rejecting {card['url']}")
                page_failures += 1
                continue
            if not eligible(card["grade"], card["contract"], title):
                print(f"[FILTER] Excluding non-staff title: {title}")
                continue
            verified.append({**card, "title": title})
            print(f"[OK] {card['grade']} | {title[:90]} | {card['url']}")

        # Don't wipe a good feed if detail extraction broke for all P/D jobs.
        if eligible_cards and not verified:
            raise RuntimeError("Eligible cards existed but no individual job detail could be verified")
        print(f"[RESULT] parsed_cards={len(raw_cards)} eligible={len(eligible_cards)} verified={len(verified)} detail_errors={page_failures}")
        return verified
    finally:
        driver.quit()


def main() -> int:
    print("=== UNFPA international professional RSS rebuild ===")
    try:
        jobs = collect_jobs()
        data = rss_xml(jobs)  # No old items appended; removes 'Pagination' pollution.
        tmp = RSS_FILE.with_suffix(".xml.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, RSS_FILE)
        print(f"[SUCCESS] Published {len(jobs)} verified current jobs to {RSS_FILE}")
        return 0
    except Exception as exc:
        print(f"[ERROR] {type(exc).__name__}: {exc}")
        print("[SAFEGUARD] Existing RSS file was NOT overwritten.")
        return 2


if __name__ == "__main__":
    sys.exit(main())

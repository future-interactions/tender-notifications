#!/usr/bin/env python3
"""
tracker.py — weekly UK procurement digest for museum/digital opportunities.

Usage:
    python tracker.py [--days N] [--seen PATH] [--html PATH]

Outputs Markdown to stdout and an HTML digest to --html (default: digest.html).
Exits non-zero on any fetch failure.
"""

import argparse
import json
import logging
import os
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(levelname)s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Optional dotenv support
# ---------------------------------------------------------------------------

def _load_dotenv(path: Path = Path(".env")) -> None:
    if not path.exists():
        return
    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)

# ---------------------------------------------------------------------------
# Keywords
# ---------------------------------------------------------------------------

# Title must contain at least one of these to be considered at all.
# Keeps results focused on digital, design and interactive work.
TITLE_REQUIRED = [
    "digital", "animation", "interaction", "design", "interactive", "film",
]

# Who the contract is for — cultural venue/client signals.
# Kept specific: "historic" and "castle" removed (too prone to substring matches
# on council names like "Castlereagh" or boilerplate "historic building" language).
VENUE_SIGNALS = [
    "museum", "gallery", "visitor attraction", "visitor centre",
    "arts centre", "science centre", "discovery centre",
    "bbc", "broadcasting",
    "zoo", "aquarium", "stately home", "national trust",
    "english heritage", "cadw", "historic england",
    "interpretation centre", "cultural venue", "exhibition centre",
    "arts organisation", "arts organization", "cultural institution",
    "living history", "open air museum", "heritage centre", "heritage site",
]

# Strong service signals — specific enough to pass without a venue signal.
STRONG_SERVICE_SIGNALS = [
    "digital interactive", "interactive exhibition", "interactive experience",
    "digital wayfinding", "immersive experience", "immersive installation",
    "immersive environment", "immersive technology", "immersive learning",
    "exhibition design", "digital interpretation", "interpretation design",
    "interactive display", "interactive installation", "projection mapping",
    "experiential design", "interactive exhibit", "digital exhibit",
    "interactive media", "digital gallery", "in-gallery",
    "digital storytelling", "digital media installation",
    "visitor experience design", "experience design",
    "immersive",
]

# Weak service signals — require a venue signal alongside them.
WEAK_SERVICE_SIGNALS = [
    "visitor experience", "audio visual", "av installation",
    "multimedia installation", "touchscreen", "touch screen", "kiosk",
    "digital experience", "digital engagement", "digital signage",
    "digital visitor", "visitor journey", "wayfinding",
    "immersive", "in-gallery",
]

# Capital/construction signals — used with venue + a specific digital hint.
CAPITAL_SIGNALS = [
    "capital project", "capital build", "new build", "redevelopment",
    "refurbishment", "fit out", "fitout", "fit-out", "renovation",
    "new development", "construction", "build contract",
]

# Digital hints for the capital path — bare "digital" removed (too vague;
# almost any modern construction project mentions it in passing).
DIGITAL_HINTS = [
    "interactive", "audio visual", "multimedia",
    "touchscreen", "immersive", "projection", "wayfinding",
    "digital experience", "digital display", "digital installation",
]

# If any of these appear in the TITLE, drop regardless of other signals.
TITLE_EXCLUSIONS = [
    "catering", "cleaning", "security guard", "grounds maintenance",
    "mountain bike", "cycling trail", "structural engineer",
    "legal services", "insurance", "payroll", "recruitment",
    "refuse", "waste collection", "recycling", "pest control",
    "electrical installation", "plumbing", "mechanical",
    "roofing", "glazing", "flooring", "arboricultural", "tree surgery",
    "groundworks", "landscaping", "gym ", "observation wheel",
    "concession", "hospitality provision", "peatland", "ecological",
    # Military / defence
    "uncrewed", "unmanned", "uav", "military", "armed forces",
]

# Terms checked against title + description combined.
BODY_EXCLUSIONS = [
    "ministry of defence",
    "defence procurement",
    "mod procurement",
]


def matches_opportunity(title: str, body: str = "") -> bool:
    """
    Gate 0: title must contain at least one of TITLE_REQUIRED.
    Two-tier match thereafter:

    1. Strong service signal alone → pass (e.g. "interactive exhibition" at a college)
    2. Weak service signal + venue signal → pass (e.g. "visitor experience" at a museum)
    3. Venue signal + capital signal + digital hint → pass (e.g. museum redevelopment
       with digital in scope)

    Title exclusions are checked first.
    """
    title_low = title.lower()

    # Gate 0: title must contain at least one core service term.
    if not any(r in title_low for r in TITLE_REQUIRED):
        return False

    if any(ex in title_low for ex in TITLE_EXCLUSIONS):
        return False

    combined = (title + " " + body).lower()
    if any(ex in combined for ex in BODY_EXCLUSIONS):
        return False

    # Tier 1: strong service signal — no venue required
    if any(s in combined for s in STRONG_SERVICE_SIGNALS):
        return True

    # Tier 2: weak service signal needs a venue alongside it
    has_venue = any(v in combined for v in VENUE_SIGNALS)
    if has_venue and any(s in combined for s in WEAK_SERVICE_SIGNALS):
        return True

    # Tier 3: capital build at a cultural venue with any digital component
    if has_venue:
        has_capital = any(c in combined for c in CAPITAL_SIGNALS)
        has_digital = any(d in combined for d in DIGITAL_HINTS)
        if has_capital and has_digital:
            return True

    return False


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Opportunity:
    title: str
    url: str
    buyer: str
    deadline: Optional[datetime]
    description: str
    source: str  # "find_a_tender" | "contracts_finder"

    @property
    def deadline_str(self) -> str:
        if self.deadline is None:
            return "not stated"
        return self.deadline.strftime("%-d %b %Y")


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------

HEADERS = {
    "User-Agent": "tender-tracker/1.0 (museum-digital-digest; +https://github.com/)",
    "Accept": "application/json",
}


def _encode_url(url: str) -> str:
    """Percent-encode any bare spaces in a URL (e.g. in cursor hrefs from CF)."""
    return url.replace(" ", "%20")


def _get_json(url: str, timeout: int = 20, _retries: int = 3) -> dict:
    url = _encode_url(url)
    log.debug("GET %s", url)
    req = urllib.request.Request(url, headers=HEADERS)
    for attempt in range(1, _retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < _retries:
                wait = 125  # CF asks for 2 minutes; use 125s to be safe
                log.warning("Rate limited (429); waiting %ds before retry %d/%d", wait, attempt, _retries)
                time.sleep(wait)
                continue
            body = exc.read(200).decode("utf-8", "ignore")
            raise RuntimeError(f"HTTP {exc.code} fetching {url}: {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc
    raise RuntimeError(f"Exhausted retries for {url}")


# ---------------------------------------------------------------------------
# Find a Tender (FTS)
# FTS has no server-side keyword filter; we fetch all tenders in the window
# and filter client-side.
# ---------------------------------------------------------------------------

FTS_BASE = "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages"
FTS_OCID_PREFIX = "ocds-h6vhtk-"
FTS_NOTICE_BASE = "https://www.find-tender.service.gov.uk/Notice/"


def _fts_notice_url(release: dict) -> str:
    # Use the release `id` field (e.g. "109735-2026") which is the actual
    # notice reference on the FTS website. Fall back to the OCID suffix only
    # if `id` is absent.
    notice_id = release.get("id") or release.get("ocid", "").removeprefix(FTS_OCID_PREFIX)
    return FTS_NOTICE_BASE + notice_id


_FTS_WANTED_TAGS = {"tender", "tenderUpdate", "planning", "planningUpdate"}


def _parse_fts_release(release: dict) -> Optional[Opportunity]:
    # Drop awarded/contracted/concluded releases — only want open opportunities.
    tags = set(release.get("tag", []))
    if tags and not (tags & _FTS_WANTED_TAGS):
        return None

    tender = release.get("tender", {})
    title = tender.get("title", "").strip()
    description = tender.get("description", "").strip()
    if not title:
        return None
    if not matches_opportunity(title, description):
        return None

    parties = release.get("parties", [])
    buyer = next(
        (p.get("name", "") for p in parties if "buyer" in p.get("roles", [])),
        release.get("buyer", {}).get("name", ""),
    )

    raw_deadline = tender.get("tenderPeriod", {}).get("endDate")
    deadline: Optional[datetime] = None
    if raw_deadline:
        try:
            deadline = datetime.fromisoformat(raw_deadline.replace("Z", "+00:00"))
        except ValueError:
            pass

    return Opportunity(
        title=title,
        url=_fts_notice_url(release),
        buyer=buyer,
        deadline=deadline,
        description=description[:300],
        source="find_a_tender",
    )


def fetch_fts(since: datetime) -> list[Opportunity]:
    """Fetch all FTS releases updated since `since` and filter client-side.

    The `stages` API param only accepts 'planning', 'tender', 'award'; it does
    not accept 'tenderUpdate'. Because `tenderUpdate` releases (amendments to
    live tenders, e.g. corrected deadlines or new lots) are tagged at the OCDS
    release level and cannot be requested via the API stage filter, we fetch
    everything and drop awarded/contracted/concluded releases in _parse_fts_release.
    """
    since_str = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    url: Optional[str] = (
        f"{FTS_BASE}?updatedFrom={since_str}&updatedTo={now_str}"
        f"&limit=100"
    )

    results: list[Opportunity] = []
    page = 0
    while url:
        page += 1
        log.info("FTS page %d: %s", page, url)
        data = _get_json(url)
        for release in data.get("releases", []):
            opp = _parse_fts_release(release)
            if opp:
                results.append(opp)
        url = data.get("links", {}).get("next")

    log.info("FTS: %d matching opportunities across %d pages", len(results), page)
    return results


# ---------------------------------------------------------------------------
# Contracts Finder (CF)
# CF supports server-side keyword filtering via its OCDS search endpoint.
# We query each primary keyword separately to maximise recall, then
# deduplicate by OCID.
# ---------------------------------------------------------------------------

CF_SEARCH_BASE = "https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search"
CF_OCID_PREFIX = "ocds-b5fd17-"
CF_NOTICE_BASE = "https://www.contractsfinder.service.gov.uk/Notice/Notice/"


def _cf_notice_url(ocid: str) -> str:
    return CF_NOTICE_BASE + ocid.removeprefix(CF_OCID_PREFIX)


def _parse_cf_release(release: dict) -> Optional[Opportunity]:
    tender = release.get("tender", {})
    title = tender.get("title", "").strip()
    description = tender.get("description", "").strip()
    if not title:
        return None

    if not matches_opportunity(title, description[:400]):
        return None

    parties = release.get("parties", [])
    buyer = next(
        (p.get("name", "") for p in parties if "buyer" in p.get("roles", [])),
        release.get("buyer", {}).get("name", ""),
    )

    raw_deadline = tender.get("tenderPeriod", {}).get("endDate")
    deadline: Optional[datetime] = None
    if raw_deadline:
        try:
            deadline = datetime.fromisoformat(raw_deadline.replace("Z", "+00:00"))
        except ValueError:
            pass

    return Opportunity(
        title=title,
        url=_cf_notice_url(release.get("ocid", "")),
        buyer=buyer,
        deadline=deadline,
        description=description[:300],
        source="contracts_finder",
    )


def fetch_cf(since: datetime) -> list[Opportunity]:
    """
    Fetch all CF notices published since `since` and filter client-side.

    CF's keyword parameter is silently ignored — it returns the same date-range
    dump regardless of query terms. A single paginated pass with client-side
    AND filtering (matches_opportunity) is therefore both simpler and more
    reliable than multiple keyword queries.

    A week of CF is ~8 pages (≈750 contracts). With 1s sleep between pages
    this completes in under 20 seconds and stays well clear of the 429 limit.
    """
    since_str = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    params = urllib.parse.urlencode({
        "publishedFrom": since_str,
        "publishedTo": now_str,
        "limit": 100,
    })
    url: Optional[str] = f"{CF_SEARCH_BASE}?{params}"

    results: list[Opportunity] = []
    seen_ocids: set[str] = set()
    page = 0
    total_scanned = 0

    while url:
        page += 1
        if page > 1:
            time.sleep(1.0)
        log.info("CF page %d", page)
        data = _get_json(url)
        releases = data.get("releases", [])
        total_scanned += len(releases)
        for release in releases:
            ocid = release.get("ocid", "")
            if ocid in seen_ocids:
                continue
            seen_ocids.add(ocid)
            opp = _parse_cf_release(release)
            if opp:
                results.append(opp)
        url = data.get("links", {}).get("next")

    log.info("CF: scanned %d contracts across %d pages, %d matched", total_scanned, page, len(results))
    return results


# ---------------------------------------------------------------------------
# Deduplication against seen.json
# ---------------------------------------------------------------------------

def load_seen(path: Path) -> dict[str, dict]:
    """
    Load seen.json.

    Format: {url: {"first_seen": iso, "deadline": iso_or_null, "title": str,
                   "buyer": str, "description": str, "source": str}}

    Migrates the old flat {url: iso_timestamp} format automatically.
    """
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Could not read %s (%s); starting fresh", path, exc)
        return {}
    # Migrate old format where values were plain strings
    migrated = {}
    for url, val in raw.items():
        if isinstance(val, str):
            migrated[url] = {"first_seen": val, "deadline": None,
                             "title": "", "buyer": "", "description": "", "source": ""}
        else:
            migrated[url] = val
    return migrated


def save_seen(path: Path, seen: dict[str, dict]) -> None:
    """Write seen.json atomically."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(seen, indent=2, sort_keys=True))
    os.replace(tmp, path)
    log.info("Saved %d entries to %s", len(seen), path)


def update_active(
    opportunities: list[Opportunity],
    seen: dict[str, dict],
) -> list[Opportunity]:
    """
    Add any new opportunities to `seen`, prune expired ones, then return
    everything still active (deadline in the future or not stated).

    This means the digest always shows the full current pipeline, not just
    what arrived this week. Opportunities disappear only once their deadline
    has passed (with a 1-day grace period).
    """
    now = datetime.now(tz=timezone.utc)
    now_iso = now.isoformat()

    # Add newly discovered opportunities
    for opp in opportunities:
        if opp.url not in seen:
            log.info("New opportunity: %s", opp.title)
            seen[opp.url] = {
                "first_seen": now_iso,
                "deadline": opp.deadline.isoformat() if opp.deadline else None,
                "title": opp.title,
                "buyer": opp.buyer,
                "description": opp.description,
                "source": opp.source,
            }
        else:
            # Update deadline if we now have one and didn't before
            if opp.deadline and not seen[opp.url].get("deadline"):
                seen[opp.url]["deadline"] = opp.deadline.isoformat()

    # Prune entries whose deadline passed more than 1 day ago
    cutoff = now - timedelta(days=1)
    expired = [
        url for url, entry in seen.items()
        if entry.get("deadline")
        and datetime.fromisoformat(entry["deadline"]) < cutoff
    ]
    for url in expired:
        log.info("Pruning expired: %s", seen[url].get("title", url))
        del seen[url]

    # Rebuild active opportunity list from the store (preserves sort order: newest first)
    active = []
    for url, entry in seen.items():
        deadline: Optional[datetime] = None
        if entry.get("deadline"):
            try:
                deadline = datetime.fromisoformat(entry["deadline"])
            except ValueError:
                pass
        active.append(Opportunity(
            title=entry.get("title", ""),
            url=url,
            buyer=entry.get("buyer", ""),
            deadline=deadline,
            description=entry.get("description", ""),
            source=entry.get("source", "find_a_tender"),
        ))

    # Sort by deadline (soonest first; no-deadline entries at the end)
    active.sort(key=lambda o: (o.deadline is None, o.deadline or datetime.max.replace(tzinfo=timezone.utc)))
    return active


# ---------------------------------------------------------------------------
# Output rendering
# ---------------------------------------------------------------------------

def _group_by_source(opps: list[Opportunity]) -> dict[str, list[Opportunity]]:
    groups: dict[str, list[Opportunity]] = {
        "find_a_tender": [],
        "contracts_finder": [],
    }
    for opp in opps:
        groups.setdefault(opp.source, []).append(opp)
    return groups


SOURCE_LABELS = {
    "find_a_tender": "Find a Tender",
    "contracts_finder": "Contracts Finder",
}


def render_markdown(opps: list[Opportunity]) -> str:
    if not opps:
        return "# Tender digest\n\nNo active opportunities.\n"

    run_date = datetime.now(tz=timezone.utc).strftime("%-d %B %Y")
    lines = [f"# Tender digest — {len(opps)} active opportunities ({run_date})\n"]

    for source, group in _group_by_source(opps).items():
        if not group:
            continue
        label = SOURCE_LABELS.get(source, source)
        lines.append(f"\n## {label}\n")
        for opp in group:
            lines.append(f"### [{opp.title}]({opp.url})")
            lines.append(f"**Buyer:** {opp.buyer}  ")
            lines.append(f"**Deadline:** {opp.deadline_str}  ")
            if opp.description:
                excerpt = opp.description.replace("\n", " ").strip()
                lines.append(f"\n{excerpt}\n")
            lines.append("")

    return "\n".join(lines)


def render_html(opps: list[Opportunity]) -> str:
    run_date = datetime.now(tz=timezone.utc).strftime("%-d %B %Y")
    count = len(opps)

    def esc(s: str) -> str:
        return (
            s.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
             .replace('"', "&quot;")
        )

    sections = []
    for source, group in _group_by_source(opps).items():
        if not group:
            continue
        label = SOURCE_LABELS.get(source, source)
        items = []
        for opp in group:
            deadline_html = esc(opp.deadline_str)
            buyer_html = esc(opp.buyer)
            title_html = esc(opp.title)
            desc_html = esc(opp.description.replace("\n", " ").strip())
            items.append(f"""
      <li style="margin-bottom:0;padding:16px 0;border-bottom:1px solid #d9d9d9;">
        <a href="{esc(opp.url)}" style="color:#1d70b8;font-weight:700;text-decoration:underline;">{title_html}</a><br>
        <span style="font-weight:400;">{buyer_html} &nbsp;&middot;&nbsp; {deadline_html}</span><br>
        <br>
        <span style="font-weight:400;font-size:14px;line-height:180%;display:block;">{desc_html}</span>
      </li>""")

        items_html = "\n".join(items)
        sections.append(f"""
  <section style="margin-bottom:32px;">
    <h2 style="font-size:12px;font-weight:700;border-bottom:1px solid #000;padding-bottom:4px;margin-bottom:16px;">{esc(label)}</h2>
    <ul style="list-style:none;padding:0;margin:0;">
      {items_html}
    </ul>
  </section>""")

    sections_html = "\n".join(sections) if sections else "<p>No active opportunities.</p>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Tender digest — {count} active opportunities ({esc(run_date)})</title>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;700&display=swap" rel="stylesheet">
  <style>
    body {{
      font-family: Inter, sans-serif;
      font-size: 12px;
      font-weight: 400;
      line-height: 150%;
      color: #000;
      max-width: 600px;
      margin: 32px auto;
      padding: 0 16px;
    }}
    h1 {{
      font-size: 12px;
      font-weight: 700;
      line-height: 150%;
      margin-bottom: 32px;
    }}
    a {{
      color: #1d70b8;
      font-weight: 700;
      text-decoration: underline;
    }}
    a:hover {{ opacity: 0.7; }}
    p, li {{ font-size: 12px; line-height: 150%; }}
  </style>
</head>
<body>
  <h1>Tender digest &mdash; {count} active opportunities ({esc(run_date)})</h1>
  {sections_html}
  <hr style="border:none;border-top:1px solid #000;margin:32px 0 16px;">
  <p style="color:#666;">
    Generated {esc(datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))} &middot;
    <a href="https://www.find-tender.service.gov.uk" style="color:#666;">Find a Tender</a>,
    <a href="https://www.contractsfinder.service.gov.uk" style="color:#666;">Contracts Finder</a>
  </p>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

def send_email(html: str, md: str, count: int) -> None:
    """Send the digest via SMTP. Silently skips if credentials are not configured."""
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT") or "587")
    user = os.environ.get("SMTP_USER", "")
    password = os.environ.get("SMTP_PASS", "")
    to = os.environ.get("EMAIL_TO", "")
    from_addr = os.environ.get("EMAIL_FROM", user)

    if not all([user, password, to]):
        log.info("Email skipped (SMTP_USER / SMTP_PASS / EMAIL_TO not set)")
        return

    run_date = datetime.now(tz=timezone.utc).strftime("%-d %B %Y")
    subject = f"Tender digest — {count} active opportunities ({run_date})"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to

    msg.attach(MIMEText(md, "plain"))
    msg.attach(MIMEText(html, "html"))

    with smtplib.SMTP(host, port) as server:
        server.ehlo()
        server.starttls()
        server.login(user, password)
        server.sendmail(from_addr, [a.strip() for a in to.split(",")], msg.as_string())

    log.info("Email sent to %s", to)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    _load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days", type=int, default=7,
        help="How many days back to search (default: 7)",
    )
    parser.add_argument(
        "--seen", type=Path, default=Path("seen.json"),
        help="Path to seen.json deduplication store",
    )
    default_html = Path(
        "opportunities-" + datetime.now(tz=timezone.utc).strftime("%y%m%d") + ".html"
    )
    parser.add_argument(
        "--html", type=Path, default=default_html,
        help="Path to write HTML output (default: opportunities-YYMMDD.html)",
    )
    parser.add_argument(
        "--no-update-seen", action="store_true",
        help="Dry run: ignore seen.json entirely (shows all matches, writes nothing)",
    )
    parser.add_argument(
        "--no-email", action="store_true",
        help="Skip sending email even if SMTP credentials are configured",
    )
    args = parser.parse_args()

    since = datetime.now(tz=timezone.utc) - timedelta(days=args.days)
    log.info("Searching for opportunities since %s", since.strftime("%Y-%m-%d"))

    # Fetch
    try:
        fts_opps = fetch_fts(since)
    except RuntimeError as exc:
        log.error("FTS fetch failed: %s", exc)
        return 1

    try:
        cf_opps = fetch_cf(since)
    except RuntimeError as exc:
        log.error("CF fetch failed: %s", exc)
        return 1

    all_opps = fts_opps + cf_opps
    log.info("Total before deduplication: %d", len(all_opps))

    # Deduplicate against seen.json (skipped entirely in dry-run mode)
    if args.no_update_seen:
        new_opps = all_opps
        log.info("--no-update-seen: showing all %d matches, seen.json untouched", len(new_opps))
    else:
        seen = load_seen(args.seen)
        before = len(seen)
        new_opps = update_active(all_opps, seen)
        log.info("Active opportunities: %d", len(new_opps))

    # Render
    md = render_markdown(new_opps)
    html = render_html(new_opps)

    # Write HTML
    args.html.write_text(html, encoding="utf-8")
    log.info("Wrote HTML to %s", args.html)

    # Update seen.json and send email (skipped in dry-run mode)
    if not args.no_update_seen:
        save_seen(args.seen, seen)
        if not args.no_email:
            try:
                send_email(html, md, len(new_opps))
            except Exception as exc:
                log.error("Email failed: %s", exc)
    else:
        log.info("--no-update-seen: skipping seen.json write and email")

    # Print Markdown to stdout
    print(md)

    if not args.no_update_seen:
        added = len(seen) - before
        log.info("Done. %d new, %d total active.", added, len(seen))
    return 0


if __name__ == "__main__":
    sys.exit(main())

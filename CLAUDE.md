# CLAUDE.md — tender-tracker

## Project purpose

tender-tracker is a lightweight Python tool that queries UK public procurement portals weekly, filters results for museum and digital-sector opportunities, deduplicates against a local `seen.json` store, and sends an HTML email digest to a configured recipient. The goal is to surface relevant contract notices without manual searching, using only public REST APIs and minimal dependencies.

## Planned file layout

```
tender-tracker/
├── main.py                # Entry point; orchestrates fetch → filter → dedupe → email
├── portals/
│   ├── __init__.py
│   ├── find_a_tender.py   # Find a Tender Service (OCDS API)
│   └── contracts_finder.py# Contracts Finder (JSON search API)
├── models.py              # Opportunity dataclass
├── dedupe.py              # seen.json read/write helpers
├── email_digest.py        # HTML + plain-text email builder and sender
├── seen.json              # Runtime state; not committed
├── .env                   # Credentials; not committed
├── .env.example           # Committed template with placeholder values
├── requirements.txt
├── tests/
│   ├── test_find_a_tender.py
│   └── test_contracts_finder.py
└── CLAUDE.md
```

## Target portals and their APIs

Both portals expose public REST APIs; no browser automation or HTML scraping is required.

**Find a Tender Service**
- Base URL: `https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages`
- Format: OCDS (Open Contracting Data Standard) JSON
- Supported params: `updatedFrom`, `updatedTo` (ISO 8601 _with time_: `2026-11-01T00:00:00Z`), `stages` (`tender`, `award`, etc.), `limit`, `cursor`
- **No `keyword` param** — filter client-side against `tender.title` + `tender.description`
- Pagination: follow `links.next` cursor until absent
- Notice URL: `https://www.find-tender.service.gov.uk/Notice/{id}` where `{id}` = OCID with `ocds-h6vhtk-` prefix stripped
- Authentication: none required

**Contracts Finder**
- Base URL: `https://www.contractsfinder.service.gov.uk/Published/Notices/OCDS/Search`
  (the previously documented `/Published/Notices/PublicSearch/Json` path returns 404)
- Format: OCDS JSON
- Supported params: `keyword` (server-side), `publishedFrom`, `publishedTo` (ISO 8601 with time), `limit`, `cursor`
- Pagination: follow `links.next` cursor; cursor URLs may contain unencoded spaces — percent-encode before use
- Rate limit: ~3 rapid requests triggers HTTP 429 "try again in 2 minutes"; build in `time.sleep` between pages and keywords
- Notice URL: `https://www.contractsfinder.service.gov.uk/Notice/Notice/{uuid}` where `{uuid}` = OCID with `ocds-b5fd17-` prefix stripped
- Authentication: none required

## Keyword filters

Apply all keywords case-insensitively. A notice matches if any keyword appears in the title or description.

**Primary (high signal)**
```
museum, gallery, heritage, cultural institution, arts organisation,
digital transformation, digitisation, digitization, collections management,
visitor experience, cultural sector
```

**Secondary (broaden if primary yields few results)**
```
web development, website redevelopment, CMS, content management,
UX, user research, accessibility audit, data migration,
archive, preservation, curation
```

## Deduplication contract

`seen.json` stores a flat object mapping opportunity URL to the ISO 8601 timestamp it was first seen:

```json
{
  "https://www.find-tender.service.gov.uk/Notice/123": "2025-11-01T09:00:00Z",
  "https://www.contractsfinder.service.gov.uk/Notice/456": "2025-11-08T09:00:00Z"
}
```

- On each run, load `seen.json` (create empty `{}` if absent).
- After filtering, drop any `Opportunity` whose URL is already a key.
- After sending the digest (or if there are no new results), write all new URLs with the current UTC timestamp back to `seen.json`.
- Never mutate `seen.json` before the email send succeeds; write atomically via a temp file + rename.

## Email format

- **MIME**: `multipart/alternative` with `text/plain` fallback and `text/html` preferred part.
- **Subject**: `Tender digest — {N} new opportunities ({date})`
- **HTML structure**: one `<section>` per portal, each opportunity as a `<li>` with title (linked), buyer name, deadline, and a one-sentence description excerpt.
- **Plain text**: same information, one opportunity per block separated by `---`.
- Send via SMTP with STARTTLS.

### Environment variables

| Variable    | Purpose                        |
|-------------|--------------------------------|
| `SMTP_HOST` | SMTP server hostname           |
| `SMTP_PORT` | SMTP port (typically 587)      |
| `SMTP_USER` | SMTP login username            |
| `SMTP_PASS` | SMTP login password            |
| `EMAIL_TO`  | Recipient address(es), comma-separated |
| `EMAIL_FROM`| Sender address (defaults to `SMTP_USER` if unset) |

Load via `python-dotenv` at startup in `main.py`; do not read `os.environ` directly in portal modules.

## Dependency constraints

- Python **3.11+**
- `requests` — HTTP calls to both APIs
- `python-dotenv` — env var loading
- `beautifulsoup4` — only if a portal response ever requires HTML parsing (avoid if possible)
- `playwright` — last resort only, for JS-rendered pages; do not add unless a portal genuinely requires it
- No Scrapy, Django, Flask, Celery, or other heavy frameworks
- Keep `requirements.txt` pinned to minor versions (`requests==2.32.*`)

## Scheduling

- Designed to run weekly via **cron** or **GitHub Actions** (see `.github/workflows/` if added later).
- `main.py` is the sole entry point; it must be runnable with `python main.py` and exit 0 on success.
- Log to stdout only; no log files. Use `logging` with level `INFO` by default, overridable via `LOG_LEVEL` env var.

## Code conventions

- No global mutable state. Pass configuration explicitly.
- Each portal module exposes a single public function:
  ```python
  def fetch_opportunities(since: datetime) -> list[Opportunity]: ...
  ```
- `Opportunity` is a `dataclasses.dataclass` defined in `models.py`:
  ```python
  @dataclass
  class Opportunity:
      title: str
      url: str
      buyer: str
      deadline: datetime | None
      description: str
      source: str  # "find_a_tender" | "contracts_finder"
  ```
- `dedupe.py` and `email_digest.py` must not import from each other.
- Tests mock HTTP using `responses` (for `requests`-based code) or `pytest-httpx`. No live network calls in tests.
- Type-annotate all public functions. Run `mypy --strict` before committing.

## What NOT to do

- **No hardcoded credentials** — not in source, not in comments, not in tests.
- **Do not commit `seen.json`** — add it to `.gitignore`; it is runtime state.
- **Do not commit `.env`** — only commit `.env.example` with placeholder values.
- **No heavy frameworks** — Scrapy, Django, etc. are out of scope and out of proportion.
- **No browser automation by default** — both target portals have REST APIs; reach for `playwright` only if that changes.
- **Do not silently swallow exceptions** — log and re-raise or exit non-zero so cron/CI surfaces failures.

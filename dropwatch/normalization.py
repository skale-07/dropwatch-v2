"""Normalization: companies, titles, locations, URLs, ATS ids, terms, dates.

Everything here is deterministic and offline. No network, no LLM.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .models import Term, TermEvidence

# --------------------------------------------------------------- companies

_LEGAL_SUFFIXES = (
    "incorporated",
    "corporation",
    "international",
    "technologies",
    "technology",
    "holdings",
    "company",
    "limited",
    "group",
    "labs",
    "inc",
    "llc",
    "l l c",
    "ltd",
    "plc",
    "co",
    "corp",
    "gmbh",
    "sa",
    "nv",
    "ag",
)

_PUNCT = re.compile(r"[^a-z0-9]+")
_WS = re.compile(r"\s+")

# Zero-width and soft-hyphen characters appear in scraped titles (seen in the
# wild as "Conversati\u200bonal AI"); they break naive matching.
_INVISIBLE = re.compile(r"[\u200b\u200c\u200d\u00ad\ufeff]")

_EMOJI = re.compile(
    "["
    "\U0001f000-\U0001faff"
    "\u2600-\u27bf"
    "\ufe0f\u2705\u274c\u2b50\u2728"
    "]"
)


def clean_text(value: str | None) -> str:
    """Collapse whitespace, drop invisible characters, keep punctuation."""
    if not value:
        return ""
    text = _INVISIBLE.sub("", str(value))
    text = text.replace("\u00a0", " ")
    return _WS.sub(" ", text).strip()


def strip_emoji(value: str) -> str:
    return _WS.sub(" ", _EMOJI.sub(" ", value)).strip()


def normalize_company(value: str | None) -> str:
    """Canonical company key: lowercase, no punctuation, no legal suffix."""
    text = strip_emoji(clean_text(value)).lower()
    text = _PUNCT.sub(" ", text).strip()
    if not text:
        return ""
    parts = [p for p in text.split(" ") if p]
    while len(parts) > 1 and parts[-1] in _LEGAL_SUFFIXES:
        parts.pop()
    if len(parts) > 1 and parts[0] == "the":
        parts.pop(0)
    return " ".join(parts)


def normalize_title(value: str | None) -> str:
    """Canonical title key: lowercase alphanumerics, single-spaced."""
    text = strip_emoji(clean_text(value)).lower()
    text = _PUNCT.sub(" ", text)
    return _WS.sub(" ", text).strip()


# --------------------------------------------------------------- locations

_US_STATES = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id",
    "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok",
    "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy", "dc", "pr",
}

_US_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire",
    "new jersey", "new mexico", "new york", "north carolina", "north dakota",
    "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont",
    "virginia", "washington", "west virginia", "wisconsin", "wyoming",
    "district of columbia", "puerto rico",
}

_US_MARKERS = (
    "united states", "usa", "u.s.", "u.s.a", "us only", "remote - usa",
    "remote, usa", "remote (us)", "us remote", "remote us",
)

# Cities that appear without a country and are unambiguously non-US.
_NON_US_MARKERS = (
    "canada", "toronto", "vancouver", "montreal", "ottawa", "waterloo, on",
    "united kingdom", "london", "cambridge, uk", "dublin", "ireland",
    "germany", "berlin", "munich", "france", "paris", "netherlands",
    "amsterdam", "switzerland", "zurich", "basel", "geneva", "india",
    "bangalore", "bengaluru", "hyderabad", "pune", "chennai", "gurgaon",
    "noida", "singapore", "japan", "tokyo", "china", "beijing", "shanghai",
    "shenzhen", "hong kong", "taiwan", "taipei", "korea", "seoul",
    "australia", "sydney", "melbourne", "israel", "tel aviv", "brazil",
    "sao paulo", "mexico city", "poland", "warsaw", "krakow", "romania",
    "bucharest", "spain", "madrid", "barcelona", "sweden", "stockholm",
    "norway", "oslo", "denmark", "copenhagen", "finland", "helsinki",
    "twn", "gbr", "ind", "can", "deu", "jpn", "chn", "sgp", "isr", "aus",
)

# Country codes and names that appear as the last comma-separated component,
# e.g. "Edinburgh, UK" or "Toronto, ON, Canada".
_NON_US_TAILS = {
    "uk", "u.k.", "gb", "gbr", "england", "scotland", "wales", "ireland",
    "ca-on", "on", "bc", "qc", "ab", "canada", "can", "mexico", "mex",
    "de", "deu", "germany", "fr", "fra", "france", "es", "esp", "spain",
    "it", "ita", "italy", "nl", "nld", "netherlands", "se", "swe", "sweden",
    "no", "nor", "dk", "dnk", "fi", "fin", "pl", "pol", "poland", "ro",
    "rou", "ch", "che", "switzerland", "at", "aut", "be", "bel", "ie",
    "irl", "pt", "prt", "cz", "cze", "hu", "hun", "gr", "grc", "tr", "tur",
    "in", "ind", "india", "sg", "sgp", "singapore", "jp", "jpn", "japan",
    "cn", "chn", "china", "hk", "hkg", "tw", "twn", "taiwan", "kr", "kor",
    "au", "aus", "australia", "nz", "nzl", "il", "isr", "israel", "br",
    "bra", "brazil", "ar", "arg", "cl", "chl", "co", "col", "za", "zaf",
    "ae", "are", "sa", "sau", "eg", "egy", "ng", "nga", "ke", "ken",
    "vn", "vnm", "th", "tha", "ph", "phl", "id", "idn", "my", "mys",
    "ua", "ukr", "rs", "srb", "bg", "bgr", "hr", "hrv", "lt", "ltu",
    "lv", "lva", "ee", "est", "remote - uk", "remote - canada", "remote - india",
}

_REMOTE_MARKERS = ("remote", "anywhere", "virtual", "wfh")

COUNTRY_US = "US"
COUNTRY_NON_US = "non-US"
COUNTRY_REMOTE_UNKNOWN = "remote-unknown"
COUNTRY_UNKNOWN = "unknown"


def split_locations(value: str | None) -> list[str]:
    """Split a location cell into individual locations.

    Handles ``<br>`` separated lists, ``+3`` overflow markers, and
    ``City, ST`` pairs that a naive comma split would break.
    """
    text = clean_text(value)
    if not text:
        return []
    text = re.sub(r"\s*\|\s*", ", ", text)
    text = re.sub(r"</?br\s*/?>", ", ", text, flags=re.IGNORECASE)
    text = text.replace(";", ",").replace("\n", ",")
    text = re.sub(r"\s*\+\s*\d+(\s*more)?\b", "", text, flags=re.IGNORECASE)
    chunks = [c.strip(" ,") for c in text.split(",")]
    out: list[str] = []
    for chunk in chunks:
        chunk = clean_text(chunk)
        if not chunk or chunk in {"—", "-", "–", "N/A", "n/a", "TBD"}:
            continue
        # "+2" / "+2 more" overflow markers carry no location information.
        if re.fullmatch(r"\+\s*\d+(\s*more)?", chunk, flags=re.IGNORECASE):
            continue
        lowered = chunk.lower()
        if out and (lowered in _US_STATES or len(chunk) == 2 and chunk.isupper()):
            out[-1] = f"{out[-1]}, {chunk}"
        elif out and lowered in _US_STATE_NAMES and len(out[-1].split()) <= 4:
            out[-1] = f"{out[-1]}, {chunk}"
        else:
            out.append(chunk)
    # Trailing "+2" inside a single string, e.g. "San Francisco, CA +2".
    cleaned = []
    for item in out:
        cleaned.append(re.sub(r"\s*\+\s*\d+(\s*more)?$", "", item).strip())
    return [c for c in cleaned if c]


def infer_country(locations: Iterable[str]) -> str:
    """Classify a job's locations as US, non-US, remote-unknown or unknown."""
    values = [clean_text(loc).lower() for loc in locations if clean_text(loc)]
    if not values:
        return COUNTRY_UNKNOWN
    any_us = False
    any_non_us = False
    any_remote = False
    for value in values:
        # US evidence is checked first, because several two-letter country
        # codes collide with US state abbreviations (IN, CA, DE, CO, …).
        tail = value.split(",")[-1].strip().rstrip(".")
        if tail in _US_STATES or tail in _US_STATE_NAMES:
            any_us = True
            continue
        if any(marker in value for marker in _US_MARKERS):
            any_us = True
            continue
        if tail in _NON_US_TAILS or any(marker in value for marker in _NON_US_MARKERS):
            any_non_us = True
            continue
        if any(marker in value for marker in _REMOTE_MARKERS):
            any_remote = True
            continue
        # A bare city we do not recognize tells us nothing.
    if any_us:
        return COUNTRY_US
    if any_remote:
        # Spec §2 source 10: remote is not assumed to be US-eligible.
        return COUNTRY_REMOTE_UNKNOWN
    if any_non_us:
        return COUNTRY_NON_US
    return COUNTRY_UNKNOWN


# -------------------------------------------------------------------- URLs

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "gclid", "fbclid", "mc_cid", "mc_eid", "ref", "referrer",
    "gh_src", "lever-source", "ashby_jid_source",
    "source", "src", "oga", "trackingid", "trk", "_ga", "igshid", "s",
}

# Parameters that are load-bearing for the application link.
KEEP_PARAMS = {
    "gh_jid", "jobid", "job_id", "jobId", "req_id", "reqid",
    "requisitionid", "id", "posting", "lang", "career_job_req_id",
    "career_ns", "company", "job", "showjob", "partnerid", "siteid",
    "pagetype", "ats",
}


def canonicalize_url(url: str | None) -> str:
    """Strip analytics noise, keep the parameters the link needs."""
    text = clean_text(url)
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not parts.scheme:
        parts = urlsplit("https://" + text)
    if parts.scheme not in {"http", "https"}:
        return text

    kept: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=False):
        lowered = key.lower()
        if lowered in KEEP_PARAMS or key in KEEP_PARAMS:
            kept.append((key, value))
        elif lowered in TRACKING_PARAMS:
            continue
        else:
            kept.append((key, value))
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, urlencode(kept), ""))


def url_host(url: str) -> str:
    try:
        return urlsplit(url).netloc.lower().removeprefix("www.")
    except ValueError:
        return ""


# ATS requisition-id extraction. Ordered: first match wins.
_ATS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("greenhouse", re.compile(r"greenhouse\.io/(?:embed/job_app\?for=[^&]+&)?.*?jobs?/(\d+)", re.I)),
    ("greenhouse", re.compile(r"[?&]gh_jid=(\d+)", re.I)),
    ("lever", re.compile(r"(?:jobs\.)?lever\.co/[^/]+/([0-9a-f-]{8,})", re.I)),
    ("ashby", re.compile(r"(?:jobs\.)?ashbyhq\.com/[^/]+/([0-9a-f-]{8,})", re.I)),
    ("workday", re.compile(r"myworkdayjobs\.com/.*?_((?:R|JR|REQ)[-_]?\d{3,})", re.I)),
    ("workday", re.compile(r"myworkdayjobs\.com/.*/job/[^/]+/[^/]*?_([A-Z0-9]{4,})(?:\?|$)", re.I)),
    ("smartrecruiters", re.compile(r"smartrecruiters\.com/[^/]+/(\d{6,})", re.I)),
    ("icims", re.compile(r"icims\.com/jobs/(\d+)", re.I)),
    ("amazon", re.compile(r"amazon\.jobs/(?:[a-z-]+/)?jobs/(\d+)", re.I)),
    ("microsoft", re.compile(r"careers\.microsoft\.com/.*?/job/(\d+)", re.I)),
    ("microsoft", re.compile(r"jobs\.careers\.microsoft\.com/.*?/job/(\d+)", re.I)),
    ("tesla", re.compile(r"tesla\.com/careers/search/job/[^/?]*?-?(\d{4,})", re.I)),
    ("oracle", re.compile(r"oraclecloud\.com/.*?/job/(\d+)", re.I)),
    ("successfactors", re.compile(r"career_job_req_id=(\d+)", re.I)),
    ("taleo", re.compile(r"taleo\.net/.*?jobid=(\d+)", re.I)),
    ("jobvite", re.compile(r"jobvite\.com/[^/]+/job/([0-9A-Za-z]{6,})", re.I)),
    ("workable", re.compile(r"workable\.com/j/([0-9A-Z]{6,})", re.I)),
    ("ultipro", re.compile(r"ultipro\.com/.*?JobId=(\d+)", re.I)),
)


def extract_ats(url: str | None) -> tuple[str, str]:
    """Return ``(ats_name, employer_job_id)`` for a job URL, else ``("","")``."""
    text = clean_text(url)
    if not text:
        return "", ""
    for name, pattern in _ATS_PATTERNS:
        match = pattern.search(text)
        if match:
            return name, match.group(1)
    return "", ""


SHORTENER_HOSTS = {
    "go.vansh.nyc", "bit.ly", "tinyurl.com", "lnkd.in", "t.co", "rb.gy",
    "shorturl.at", "simplify.jobs", "applyguy.ai", "startup-seeker.com",
    "headcountlabs.com",
}


def is_indirect_url(url: str) -> bool:
    """True when a URL points at an aggregator/shortener, not the employer."""
    host = url_host(url)
    if not host:
        return False
    return any(host == known or host.endswith("." + known) for known in SHORTENER_HOSTS)


# ------------------------------------------------------------------- terms

_TERM_PATTERNS: tuple[tuple[re.Pattern[str], Term, str], ...] = (
    (re.compile(r"\b(fall|autumn)\s*'?\s*(20)?27\b", re.I), Term.FALL_2027, "fall 2027"),
    (re.compile(r"\b(20)?27\s+(fall|autumn)\b", re.I), Term.FALL_2027, "fall 2027"),
    (re.compile(r"\bsummer\s*'?\s*(20)?27\b", re.I), Term.SUMMER_2027, "summer 2027"),
    (re.compile(r"\b(20)?27\s+summer\b", re.I), Term.SUMMER_2027, "summer 2027"),
)

_OFF_CYCLE_FALL_2027 = re.compile(
    r"\b(aug(ust)?|sep(t|tember)?|oct(ober)?|nov(ember)?|dec(ember)?)"
    r"[^.\n]{0,24}\b(20)?27\b",
    re.I,
)

_WRONG_CYCLE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsummer\s*'?\s*(20)?26\b", re.I), "summer 2026"),
    (re.compile(r"\b(fall|autumn)\s*'?\s*(20)?26\b", re.I), "fall 2026"),
    (re.compile(r"\b(spring|winter)\s*'?\s*(20)?26\b", re.I), "spring/winter 2026"),
    (re.compile(r"\bsummer\s*'?\s*(20)?28\b", re.I), "summer 2028"),
    (re.compile(r"\b(fall|autumn|spring|winter)\s*'?\s*(20)?28\b", re.I), "2028 cycle"),
    (re.compile(r"\b(spring|winter)\s*'?\s*(20)?27\b", re.I), "spring/winter 2027"),
)


def detect_term(text: str | None) -> tuple[Term, str]:
    """Classify free text into a recruiting cycle.

    A string naming several cycles (``Spring or Summer 2027``) resolves to the
    target cycle it contains — Fall 2027 wins over Summer 2027, and both win
    over an unwanted cycle mentioned in the same string.
    """
    value = clean_text(text)
    if not value:
        return Term.UNKNOWN, ""
    hits: list[tuple[Term, str]] = []
    for pattern, term, detail in _TERM_PATTERNS:
        if pattern.search(value):
            hits.append((term, detail))
    if not hits and _OFF_CYCLE_FALL_2027.search(value) and re.search(
        r"\bintern|\bco-?op", value, re.I
    ):
        hits.append((Term.FALL_2027, "aug-dec 2027 off-cycle"))
    if hits:
        hits.sort(key=lambda item: item[0].rank)
        return hits[0]
    for pattern, detail in _WRONG_CYCLE_PATTERNS:
        if pattern.search(value):
            return Term.OTHER, detail
    return Term.UNKNOWN, ""


def resolve_term(
    candidates: Iterable[tuple[str | None, TermEvidence]],
) -> tuple[Term, TermEvidence, str]:
    """Pick the best term from several pieces of evidence.

    Evidence is weighed by reliability first (spec §3), then by term priority.
    An explicitly wrong cycle from strong evidence beats a guess from weak
    evidence, so a "Fall 2026" title is not rescued by a source-wide cycle.
    """
    found: list[tuple[int, int, Term, TermEvidence, str]] = []
    for text, evidence in candidates:
        term, detail = detect_term(text)
        if term is Term.UNKNOWN:
            continue
        found.append((evidence.strength, term.rank, term, evidence, detail))
    if not found:
        return Term.UNKNOWN, TermEvidence.NONE, ""
    found.sort(key=lambda item: (item[0], item[1]))
    _, _, term, evidence, detail = found[0]
    return term, evidence, detail


# ------------------------------------------------------------------- dates

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def parse_date(value: str | int | float | None, today: datetime | None = None) -> str:
    """Parse the date formats the sources use into an ISO date string.

    Supports epoch seconds, ISO dates/datetimes, ``Dec 31``, ``Dec 31, 2026``,
    ``31 Dec 2026`` and ``2026-12-31``. Returns ``""`` when unparseable.
    """
    if value is None or value == "":
        return ""
    now = today or datetime.now(timezone.utc)
    if isinstance(value, (int, float)) or (
        isinstance(value, str) and value.isdigit() and len(value) >= 9
    ):
        try:
            seconds = float(value)
            if seconds > 1e11:  # milliseconds
                seconds /= 1000.0
            return datetime.fromtimestamp(seconds, tz=timezone.utc).date().isoformat()
        except (ValueError, OSError, OverflowError):
            return ""
    text = clean_text(str(value))
    if not text:
        return ""
    iso_match = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if iso_match:
        return iso_match.group(0)
    match = re.match(
        r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?$", text
    )
    if match:
        month = _MONTHS.get(match.group(1)[:3].lower())
        if month:
            day = int(match.group(2))
            year = int(match.group(3)) if match.group(3) else now.year
            if not match.group(3) and month > now.month + 1:
                year -= 1  # "Dec 31" seen in January means last year
            try:
                return datetime(year, month, day, tzinfo=timezone.utc).date().isoformat()
            except ValueError:
                return ""
    match = re.match(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?\s*(\d{4})?$", text)
    if match:
        month = _MONTHS.get(match.group(2)[:3].lower())
        if month:
            year = int(match.group(3)) if match.group(3) else now.year
            try:
                return (
                    datetime(year, month, int(match.group(1)), tzinfo=timezone.utc)
                    .date()
                    .isoformat()
                )
            except ValueError:
                return ""
    return ""


_AGE_PATTERN = re.compile(r"^(\d+)\s*([dhwmy])", re.I)


def is_age_text(value: str) -> bool:
    """True for volatile "age" cells such as ``4d`` or ``12 h``."""
    return bool(_AGE_PATTERN.match(clean_text(value)))


# ------------------------------------------------------------------ degrees

_PHD_ONLY = re.compile(r"\b(ph\.?d|doctoral|doctorate)\b", re.I)
_MASTERS_ONLY = re.compile(r"\b(m\.?s\.?|master'?s?|mba|graduate student)\b", re.I)
_UNDERGRAD = re.compile(r"\b(undergrad(uate)?|bachelor'?s?|b\.?s\.?|freshman|sophomore|junior|senior)\b", re.I)


def classify_degrees(*texts: str | None) -> tuple[str, bool]:
    """Summarize degree requirements.

    Returns ``(description, graduate_only)``. ``graduate_only`` is True only
    when the text names an advanced degree and never names an undergraduate
    one — a listing open to "BS/MS/PhD" is not graduate-only.
    """
    joined = " ".join(clean_text(t) for t in texts if t)
    if not joined:
        return "", False
    has_phd = bool(_PHD_ONLY.search(joined))
    has_masters = bool(_MASTERS_ONLY.search(joined))
    has_undergrad = bool(_UNDERGRAD.search(joined))
    parts = []
    if has_undergrad:
        parts.append("undergraduate")
    if has_masters:
        parts.append("masters")
    if has_phd:
        parts.append("phd")
    description = "/".join(parts)
    return description, (has_phd or has_masters) and not has_undergrad


_GRAD_YEAR = re.compile(r"\b(?:graduat\w*|class of|degree)\D{0,30}(20\d{2})", re.I)
_GRAD_YEAR_RANGE = re.compile(r"\b(20[2-3]\d)\s*(?:-|–|to|and)\s*(20[2-3]\d)\b")


def extract_graduation_years(*texts: str | None) -> list[int]:
    """Graduation years a posting names, if any."""
    joined = " ".join(clean_text(t) for t in texts if t)
    years: set[int] = set()
    for match in _GRAD_YEAR.finditer(joined):
        years.add(int(match.group(1)))
        # "graduating in 2029 or 2030" names more than one year.
        tail = joined[match.end() : match.end() + 24]
        if re.match(r"\s*(or|,|/|and|-|to|through)\s*20\d{2}", tail):
            years.update(int(y) for y in re.findall(r"20\d{2}", tail))
    for match in _GRAD_YEAR_RANGE.finditer(joined):
        start, end = int(match.group(1)), int(match.group(2))
        if 0 < end - start <= 6:
            years.update(range(start, end + 1))
    return sorted(years)

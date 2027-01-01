"""Cross-source deduplication (spec §10).

Identity is established in descending order of confidence:

1. normalized employer + employer requisition id (Greenhouse, Lever, Ashby,
   Workday, SmartRecruiters, iCIMS, Amazon, Microsoft, Tesla, …);
2. the canonical direct application URL;
3. a known alias between an aggregator URL and the employer URL;
4. a conservative comparison of employer, title, term and primary location.

Two different requisition ids are never collapsed, however similar the
titles, and the same opening seen in five repositories is one job.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import Job, JobStatus, Term, TermEvidence, merge_lists, utcnow_iso
from .normalization import (
    canonicalize_url,
    clean_text,
    is_indirect_url,
    normalize_company,
)

_LOCATION_NOISE = re.compile(r"\b(hybrid|remote|onsite|on-site|hq|office|usa|us)\b", re.I)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def location_key(locations: list[str]) -> str:
    """A conservative key for the primary location."""
    if not locations:
        return ""
    primary = _LOCATION_NOISE.sub(" ", locations[0].lower())
    primary = _NON_ALNUM.sub(" ", primary).strip()
    parts = primary.split()
    return " ".join(parts[:3])


def title_key(job: Job) -> str:
    """Title key with the cycle words removed, so a renamed cycle still matches."""
    text = job.normalized_title
    text = re.sub(r"\b(summer|fall|autumn|spring|winter)\b", " ", text)
    text = re.sub(r"\b20\d{2}\b", " ", text)
    text = re.sub(r"\b(intern|internship|co op|coop)\b", " intern ", text)
    return " ".join(text.split())


def dedupe_keys(job: Job) -> list[str]:
    """Every key a job should be findable by, strongest first."""
    keys: list[str] = []
    if job.normalized_company and job.employer_job_id:
        keys.append(f"ats:{job.normalized_company}:{job.employer_job_id.lower()}")
    if job.canonical_apply_url:
        keys.append(f"url:{job.canonical_apply_url}")
    # The fuzzy key is always recorded so that a posting republished through
    # an aggregator link can still be matched to the direct one. Two jobs with
    # different requisition ids are never merged on it (see `compatible`).
    if job.normalized_company and title_key(job):
        keys.append(
            "fuzzy:"
            + "|".join(
                [
                    job.normalized_company,
                    title_key(job),
                    job.term.value,
                    location_key(job.locations),
                ]
            )
        )
    return keys


def lookup_keys(job: Job, alias_urls: list[str] | None = None) -> list[str]:
    """Keys to search existing state with, including known URL aliases."""
    keys = dedupe_keys(job)
    for alias in alias_urls or []:
        canonical = canonicalize_url(alias)
        if canonical:
            keys.append(f"url:{canonical}")
    return keys


def compatible(existing: Job, incoming: Job) -> bool:
    """Whether two records may describe the same opening.

    Distinct employer requisition ids are never collapsed, however alike the
    rest of the listing looks.
    """
    if existing.employer_job_id and incoming.employer_job_id:
        if (existing.ats, existing.employer_job_id.lower()) != (
            incoming.ats,
            incoming.employer_job_id.lower(),
        ):
            return False
    return True


@dataclass
class MergeOutcome:
    job: Job
    is_new: bool
    changed: bool = False
    notes: list[str] = field(default_factory=list)


def merge_jobs(existing: Job, incoming: Job, now: str | None = None) -> MergeOutcome:
    """Fold a newly seen record into the job already on file.

    The stored job keeps its discovery date and alert history; the incoming
    record contributes fresher metadata, extra sources, and a stronger term
    when its evidence is better.
    """
    timestamp = now or utcnow_iso()
    merged = Job.from_dict(existing.to_dict())
    changed = False
    notes: list[str] = []

    merged.last_seen_at = timestamp

    before = (
        merged.source_repositories,
        merged.source_urls,
        merged.source_record_ids,
        merged.locations,
    )
    merged.source_repositories = merge_lists(
        merged.source_repositories, incoming.source_repositories
    )
    merged.source_urls = merge_lists(merged.source_urls, incoming.source_urls)
    merged.source_record_ids = merge_lists(
        merged.source_record_ids, incoming.source_record_ids
    )
    merged.locations = merge_lists(merged.locations, incoming.locations)
    if before != (
        merged.source_repositories,
        merged.source_urls,
        merged.source_record_ids,
        merged.locations,
    ):
        changed = True

    # Stronger term evidence wins; equal evidence prefers the higher-priority
    # cycle so a Fall 2027 reading is not lost to a Summer 2027 one.
    if incoming.term is not Term.UNKNOWN:
        better_evidence = incoming.term_evidence.strength < merged.term_evidence.strength
        same_evidence = incoming.term_evidence.strength == merged.term_evidence.strength
        if merged.term is Term.UNKNOWN or better_evidence or (
            same_evidence and incoming.term.rank < merged.term.rank
        ):
            if (merged.term, merged.term_evidence) != (
                incoming.term,
                incoming.term_evidence,
            ):
                notes.append(
                    f"term {merged.term.value} -> {incoming.term.value} "
                    f"({incoming.term_evidence.value})"
                )
                changed = True
            merged.term = incoming.term
            merged.term_evidence = incoming.term_evidence
            merged.term_detail = incoming.term_detail or merged.term_detail

    # A direct employer link always beats an aggregator redirect.
    gained_requisition = bool(incoming.employer_job_id) and not merged.employer_job_id
    if gained_requisition:
        merged.employer_job_id = incoming.employer_job_id
        merged.ats = incoming.ats or merged.ats
        changed = True
    upgrades_link = incoming.canonical_apply_url and (
        not merged.canonical_apply_url
        or gained_requisition
        or (is_indirect_url(merged.canonical_apply_url)
            and not is_indirect_url(incoming.canonical_apply_url))
    )
    if upgrades_link:
        merged.apply_url = incoming.apply_url or merged.apply_url
        merged.canonical_apply_url = incoming.canonical_apply_url
        changed = True

    for field_name in ("category", "degree_eligibility", "graduation_year_eligibility"):
        if not getattr(merged, field_name) and getattr(incoming, field_name):
            setattr(merged, field_name, getattr(incoming, field_name))
            changed = True

    if incoming.employer_posted_at and (
        not merged.employer_posted_at
        or incoming.employer_posted_at < merged.employer_posted_at
    ):
        merged.employer_posted_at = incoming.employer_posted_at
        changed = True

    if incoming.country == "US" and merged.country != "US":
        merged.country = "US"
        changed = True

    if incoming.priority and not merged.priority:
        merged.priority = True
        changed = True

    # A listing that reappears as open after being closed is reopened in
    # place: status changes, but no new-opening alert is produced.
    if incoming.status is JobStatus.ACTIVE and merged.status is JobStatus.CLOSED:
        merged.status = JobStatus.ACTIVE
        notes.append("reopened under the same requisition id")
        changed = True
    elif incoming.status is JobStatus.CLOSED and merged.status is JobStatus.ACTIVE:
        merged.status = JobStatus.CLOSED
        notes.append("closed upstream")
        changed = True

    merged.notes = merge_lists(merged.notes, incoming.notes, notes)
    return MergeOutcome(job=merged, is_new=False, changed=changed, notes=notes)


class Deduplicator:
    """Resolves jobs against stored state and an in-run index."""

    def __init__(self, storage, alias_lookup=None):
        self.storage = storage
        self.alias_lookup = alias_lookup or storage.get_alias
        self._seen_this_run: dict[str, str] = {}

    def _alias_urls(self, job: Job) -> list[str]:
        urls = []
        for url in [job.canonical_apply_url, *job.source_urls]:
            alias = self.alias_lookup(canonicalize_url(url))
            if alias:
                urls.append(alias)
        return urls

    def resolve(self, job: Job, now: str | None = None) -> MergeOutcome:
        """Find an existing job for this record and merge, or mark it new."""
        keys = lookup_keys(job, self._alias_urls(job))
        existing: Job | None = None
        for key in keys:
            candidate: Job | None = None
            job_id = self._seen_this_run.get(key)
            if job_id:
                candidate = self.storage.get_job(job_id)
            if candidate is None:
                candidate = self.storage.find_job_by_key(key)
            if candidate is not None and compatible(candidate, job):
                existing = candidate
                break

        if existing is None:
            outcome = MergeOutcome(job=job, is_new=True, changed=True)
        else:
            outcome = merge_jobs(existing, job, now=now)
            outcome.job.job_id = existing.job_id

        for key in dedupe_keys(outcome.job) + keys:
            self._seen_this_run[key] = outcome.job.job_id
        return outcome

    def persist(self, outcome: MergeOutcome) -> None:
        keys = lookup_keys(outcome.job, self._alias_urls(outcome.job))
        self.storage.save_job(outcome.job, keys=keys)


def canonical_company(value: str) -> str:
    return normalize_company(clean_text(value))


__all__ = [
    "Deduplicator",
    "MergeOutcome",
    "compatible",
    "dedupe_keys",
    "location_key",
    "lookup_keys",
    "merge_jobs",
    "title_key",
]

"""Turn raw source records into normalized, classified :class:`Job` objects."""

from __future__ import annotations

from dataclasses import dataclass

from .classification import Classification, Classifier
from .config import CompanyConfig, FeedConfig, SourceConfig
from .models import (
    Eligibility,
    Job,
    JobStatus,
    RawRecord,
    Term,
    TermEvidence,
    utcnow_iso,
)
from .normalization import (
    COUNTRY_REMOTE_UNKNOWN,
    canonicalize_url,
    classify_degrees,
    clean_text,
    extract_graduation_years,
    extract_ats,
    infer_country,
    is_indirect_url,
    normalize_company,
    normalize_title,
    parse_date,
    resolve_term,
)


@dataclass
class BuildResult:
    job: Job | None
    classification: Classification
    reason: str = ""

    @property
    def kept(self) -> bool:
        return self.job is not None


class JobBuilder:
    """Builds normalized jobs and decides which listings are worth keeping."""

    def __init__(
        self,
        companies: CompanyConfig,
        classifier: Classifier,
        graduation_year: int = 2029,
    ):
        self.companies = companies
        self.classifier = classifier
        self.graduation_year = graduation_year

    def build(
        self,
        record: RawRecord,
        source: SourceConfig,
        feed: FeedConfig,
        now: str | None = None,
    ) -> BuildResult:
        """Normalize and classify one raw record."""
        timestamp = now or utcnow_iso()

        category_hint = record.category_hint or feed.category
        classification = self.classifier.classify(
            title=record.title,
            category_hint=category_hint,
            source_is_internship_only=True,
            extra_text=record.degree_text,
        )
        if not classification.included:
            return BuildResult(None, classification, classification.reason)

        company_display = self.companies.canonical_name(record.company)
        company_key = normalize_company(company_display)

        structured_terms = record.extra.get("structured_terms") or []
        cycle_hint = feed.cycle_hint if feed.cycle_hint is not None else source.cycle_hint
        term, evidence, detail = resolve_term(
            [
                (" ; ".join(structured_terms), TermEvidence.STRUCTURED_METADATA),
                (record.term_text or record.title, TermEvidence.TITLE),
                (record.title, TermEvidence.TITLE),
                (record.section, TermEvidence.SOURCE_SECTION),
                (cycle_hint, TermEvidence.SOURCE_CYCLE),
            ]
        )

        apply_url = clean_text(record.apply_url)
        canonical = canonicalize_url(apply_url)
        ats, employer_job_id = extract_ats(canonical)

        locations = [clean_text(loc) for loc in record.locations if clean_text(loc)]
        country = infer_country(locations)
        if record.extra.get("country_unknown") and country != "US":
            country = COUNTRY_REMOTE_UNKNOWN

        degree_description, graduate_only = classify_degrees(
            record.degree_text, record.title
        )
        graduation_years = extract_graduation_years(record.title, record.degree_text)

        job = Job(
            employer_job_id=employer_job_id,
            company=company_display or clean_text(record.company),
            normalized_company=company_key,
            title=clean_text(record.title),
            normalized_title=normalize_title(record.title),
            category=classification.category,
            locations=locations,
            country=country,
            term=term,
            term_evidence=evidence,
            apply_url=apply_url,
            canonical_apply_url=canonical,
            source_urls=[apply_url] if apply_url else [],
            source_repositories=[source.repo],
            source_record_ids=(
                [f"{source.id}:{record.source_record_id}"] if record.source_record_id else []
            ),
            employer_posted_at=parse_date(record.posted_at or record.posted_text),
            first_seen_at=timestamp,
            last_seen_at=timestamp,
            status=JobStatus.CLOSED if record.closed else JobStatus.ACTIVE,
            degree_eligibility=degree_description,
            graduation_year_eligibility=(
                ", ".join(str(y) for y in graduation_years) if graduation_years else ""
            ),
            priority=self.companies.is_priority(company_display),
            ats=ats,
            term_detail=detail,
            classification_reason=classification.reason,
        )
        job.job_id = job.compute_job_id()

        # Eligibility from what the source alone tells us. Employer
        # verification may upgrade or reject this later.
        job.eligibility, job.eligibility_reason = self._source_eligibility(
            job, graduate_only, graduation_years
        )
        if job.eligibility is Eligibility.INELIGIBLE:
            return BuildResult(
                None,
                Classification(False, reason=job.eligibility_reason),
                job.eligibility_reason,
            )

        if is_indirect_url(canonical):
            job.notes.append("apply link is an aggregator redirect")
        return BuildResult(job, classification)

    # -- eligibility -------------------------------------------------------

    def _source_eligibility(
        self, job: Job, graduate_only: bool, graduation_years: list[int]
    ) -> tuple[Eligibility, str]:
        if graduate_only:
            return Eligibility.INELIGIBLE, "advanced degree required"
        if graduation_years and self.graduation_year not in graduation_years:
            return (
                Eligibility.INELIGIBLE,
                "graduation window "
                + "/".join(str(y) for y in graduation_years)
                + f" excludes {self.graduation_year}",
            )
        if job.country == "non-US":
            return Eligibility.INELIGIBLE, "listing is outside the United States"
        if job.country == "US":
            if job.term.is_target:
                return Eligibility.LIKELY_ELIGIBLE, "US listing in a target cycle"
            return Eligibility.UNKNOWN, "US listing, recruiting cycle unconfirmed"
        if job.country == COUNTRY_REMOTE_UNKNOWN:
            return Eligibility.UNKNOWN, "remote listing; US eligibility unconfirmed"
        return Eligibility.UNKNOWN, "location unknown"


def summarize_term(term: Term) -> str:
    return term.label

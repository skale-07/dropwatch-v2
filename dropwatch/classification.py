"""Deterministic role classification (spec §4).

A listing is kept only when all of these hold:

1. it is an internship or co-op (title marker, or the source is an
   internship-only feed);
2. it is not an excluded kind of role (quant, PM, sales, hardware-only,
   graduate-only, …);
3. its title matches one technical category's include patterns.

Nothing is classified from a bare keyword: "AI", "data", "technology" and
"engineering" on their own never qualify a title.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import ClassificationConfig
from .normalization import clean_text, normalize_title


@dataclass
class Classification:
    included: bool
    category: str = ""
    category_key: str = ""
    reason: str = ""

    @property
    def excluded(self) -> bool:
        return not self.included


class Classifier:
    """Applies the configured classification rules."""

    def __init__(self, config: ClassificationConfig):
        self.config = config

    # -- helpers -----------------------------------------------------------

    def _matches_any(self, patterns, text: str) -> str:
        for pattern in patterns:
            if pattern.search(text):
                return pattern.pattern
        return ""

    def looks_like_internship(self, title: str) -> bool:
        text = normalize_title(title)
        if not text:
            return False
        if self._matches_any(self.config.not_internship, text):
            return False
        return bool(self._matches_any(self.config.internship_markers, text))

    # -- main entry point --------------------------------------------------

    def classify(
        self,
        title: str,
        category_hint: str = "",
        source_is_internship_only: bool = True,
        extra_text: str = "",
    ) -> Classification:
        """Classify one listing.

        ``category_hint`` is the upstream source's own category label, used
        only to *exclude* (a row filed under "Quant" is rejected) and never to
        include on its own.
        """
        raw_title = clean_text(title)
        if not raw_title:
            return Classification(False, reason="empty title")
        text = normalize_title(raw_title)
        haystack = f"{text} {normalize_title(extra_text)}".strip()

        not_intern = self._matches_any(self.config.not_internship, text)
        if not_intern:
            return Classification(False, reason=f"not an internship: /{not_intern}/")

        is_internship = bool(self._matches_any(self.config.internship_markers, text))
        if not is_internship and not source_is_internship_only:
            return Classification(False, reason="no internship marker in title")

        hint = clean_text(category_hint).lower()
        for excluded_hint in self.config.excluded_category_hints:
            if excluded_hint and excluded_hint in hint:
                return Classification(
                    False, reason=f"source category excluded: {category_hint}"
                )

        for group, patterns in self.config.exclude.items():
            hit = self._matches_any(patterns, haystack)
            if hit:
                return Classification(False, reason=f"excluded ({group}): /{hit}/")

        for category in self.config.categories:
            hit = self._matches_any(category.include, text)
            if not hit:
                continue
            if category.requires_engineering_context and not self._matches_any(
                self.config.engineering_context, text
            ):
                continue
            return Classification(
                included=True,
                category=category.label,
                category_key=category.key,
                reason=f"{category.key}: /{hit}/",
            )

        return Classification(False, reason="no technical category matched")

"""dropwatch: hourly internship-listing drop watcher.

A dependency-light, LLM-free scanner that watches GitHub internship-listing
repositories, extracts newly added roles from incremental commit diffs, filters
them against employer watchlists, and delivers deduplicated notifications.
"""

__version__ = "1.0.0"

__all__ = ["__version__"]

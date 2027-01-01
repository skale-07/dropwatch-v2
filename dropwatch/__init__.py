"""dropwatch: deterministic internship monitoring for Summer/Fall 2027.

No LLM API is called anywhere in this package. The hourly pipeline is plain
Python: git/GitHub reads, deterministic parsing, rule-based classification,
SQLite state, and Telegram delivery.
"""

__version__ = "2.0.0"

__all__ = ["__version__"]

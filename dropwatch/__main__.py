"""Allow ``python -m dropwatch`` as an alias for the ``dropwatch`` command."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())

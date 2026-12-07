"""Compatibility entry point for the vacancy coverage audit."""

import sys
from pathlib import Path


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.trudvsem import main as audit_main

    return audit_main()


if __name__ == "__main__":
    sys.exit(main())

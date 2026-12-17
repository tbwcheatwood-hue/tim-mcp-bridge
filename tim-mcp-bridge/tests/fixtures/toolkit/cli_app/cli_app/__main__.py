"""Executable entry point for the CLI sample (usable as a zipapp)."""

try:  # imported as part of the cli_app package
    from .core import format_sum
except ImportError:  # zipapp root has core.py beside __main__.py
    from core import format_sum


def main() -> int:
    print(format_sum(2, 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

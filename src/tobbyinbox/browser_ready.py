"""Delay the first chat prompt until the browser tools have been advertised."""

from pathlib import Path
import sys
import time


def main() -> int:
    ready = Path(sys.argv[1])
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if ready.is_file():
            return 0
        time.sleep(0.1)

    print("TabBraid did not finish loading its tools. Check the browser installation.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

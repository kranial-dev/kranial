"""Allow ``python -m kranial``."""

import sys

from kranial import main

if __name__ == "__main__":
    sys.exit(main())

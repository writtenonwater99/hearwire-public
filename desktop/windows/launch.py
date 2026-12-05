"""Run-key launcher anchored to the installed checkout, independent of cwd."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from desktop.windows.app import main

if __name__ == "__main__":
    raise SystemExit(main())

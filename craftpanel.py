#!/usr/bin/env python3
"""CraftPanel launcher. Run with any of:  ./craftpanel   |   python craftpanel   |   python3 craftpanel.py

Commands: (none) = terminal menu, web, doctor, list, setup, test. Add --help for details.
"""
import os
import sys
from pathlib import Path

# KDE prints "Icon theme ... not found" when a KDE program starts (the browser opened from the panel can
# trigger it). It has nothing to do with CraftPanel, so its log category is turned off here.
os.environ.setdefault("QT_LOGGING_RULES", "kf.iconthemes.warning=false")

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

if sys.version_info < (3, 10):
    sys.exit(f"CraftPanel needs Python 3.10 or newer (found {sys.version.split()[0]}).")

from craftpanel_app.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())

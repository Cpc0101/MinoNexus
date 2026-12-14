from __future__ import annotations

import os
import sys


def _unshadow_stdlib() -> None:
    package_dir = os.path.dirname(os.path.abspath(__file__))
    while sys.path and os.path.abspath(sys.path[0] or os.getcwd()) == package_dir:
        sys.path.pop(0)
    root = os.path.dirname(package_dir)
    if root and root not in sys.path:
        sys.path.insert(0, root)


_unshadow_stdlib()

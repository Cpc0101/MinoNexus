#!/usr/bin/env python3
"""Compatibility entry for .194 bounded durable pulses, not a second scheduler.

The frozen mixed-unit/thread-tick fixture remains in commit 1f317bf.
"""
from check_durable_run_reconciliation import main


if __name__ == '__main__':
    main()

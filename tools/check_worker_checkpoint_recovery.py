#!/usr/bin/env python3
"""Compatibility entry for checkpoint recovery on the .194 durable scheduler.

The frozen pre-.194 thread/tick fixture remains in commit 1f317bf.
"""
from check_194_worker_lock_integration import main


if __name__ == '__main__':
    main()

"""Backward-compatible entry point for redis worker.

Canonical implementation has moved to `workers.queue_worker`.
"""

from __future__ import annotations

from gotham.interface.workers.xbrl_worker import main

if __name__ == "__main__":
    main()

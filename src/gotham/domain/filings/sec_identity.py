"""The default identity this system sends to SEC (F8, D-132).

SEC asks every client to send a User-Agent that names who is calling. The
configured ``SEC_USER_AGENT`` wins; this is the fallback when it is unset or
blank. It lives in the domain layer so application and infrastructure code use
the same value. Before D-132, five call sites had five different defaults.
"""

from __future__ import annotations

DEFAULT_SEC_USER_AGENT = "earning-agents data-pipeline@truegrids.com"

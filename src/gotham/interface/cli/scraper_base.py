"""Shared names of the ``SECDataScraperApp`` and ``main`` CLI modules (D-145)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from gotham.interface.cli.progress_ui import ProgressManager

# the root logger, as ``LoggerConfig.setup_logging`` returns it
logger = logging.getLogger()


class ScraperMixinBase:
    """Base of the app mixins: names owned by other mixins or by
    ``SECDataScraperApp`` resolve on the combined class."""

    if TYPE_CHECKING:
        # declared: ``if self.progress is not None`` guards would narrow Any
        progress: ProgressManager

        def __getattr__(self, name: str) -> Any: ...

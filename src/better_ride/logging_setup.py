"""Central logging setup. Logging instead of print, everywhere."""

from __future__ import annotations

import logging

_CONFIGURED = False


# Libraries that log full request URLs at INFO. HAPI carries its access key in
# the URL, so their INFO lines would put the key into the server journal.
_URL_LOGGING_LIBRARIES = ("httpx", "httpcore")


def setup_logging(level: str = "INFO") -> None:
    """Configure the root logger once, idempotently."""
    global _CONFIGURED
    for name in _URL_LOGGING_LIBRARIES:
        logging.getLogger(name).setLevel(logging.WARNING)
    if _CONFIGURED:
        return
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)

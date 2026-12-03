"""Structured JSON logging for the scheduler (Section 39/41).

Same processor chain as the API and worker; never log secrets (database
and broker URLs contain credentials and must not be passed as log fields).
"""

import logging as stdlib_logging
import sys

import structlog


def configure_logging(level: str = "INFO") -> None:
    stdlib_logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(stdlib_logging, level.upper(), stdlib_logging.INFO)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    structlog.contextvars.bind_contextvars(service="scheduler")

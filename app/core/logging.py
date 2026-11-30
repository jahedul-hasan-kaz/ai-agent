"""
Log format: loguru's default plus the request id, so the lines one chat request writes (prompt, tools, model
warnings, the timing summary) can be picked out of concurrent traffic:

    2026-11-30 14:02:11.532 | INFO     | 7c1e2a | app.tools.registry:run:241 - tool Validate_Appointment ok=True ms=3

Lines outside a request show "-".
"""
import sys

from loguru import logger

FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | <magenta>{extra[req]: <6}</magenta> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>"
)


def setup_logging(level: str = "DEBUG") -> None:
    logger.remove()
    logger.configure(extra={"req": "-"})
    logger.add(sys.stderr, level=level, format=FORMAT)  # loguru's own defaults otherwise

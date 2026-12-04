"""Timestamped console and rotating file logging for xau-grid-bot."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOGGER_NAME = "xau_grid_bot"
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def get_logger(name=None):
    if not name:
        return logging.getLogger(LOGGER_NAME)
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


def setup_logging(log_dir="logs", filename="bot.log", max_bytes=5 * 1024 * 1024, backup_count=5):
    """Configure timestamped stdout + rotating file logging once at startup."""
    root = logging.getLogger(LOGGER_NAME)
    root.setLevel(logging.INFO)
    if root.handlers:
        return root

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    log_path = Path(log_dir)
    log_path.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_path / filename,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    root.propagate = False
    return root

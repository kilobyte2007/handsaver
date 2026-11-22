"""Logging configuration: console + rotating file in the app data directory."""
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

from .config import app_dir


def setup_logger(level="INFO", name="handsaver"):
    logger = logging.getLogger(name)
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    if logger.handlers:
        return logger

    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s",
                            "%Y-%m-%d %H:%M:%S")

    if sys.stderr is not None:  # pythonw / --noconsole have no stderr
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        logger.addHandler(console)

    try:
        log_dir = app_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(log_dir / "handsaver.log", maxBytes=2 * 1024 * 1024,
                                 backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass

    return logger

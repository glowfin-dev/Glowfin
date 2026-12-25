import logging

import pytest

from glowfin.utils import logger as logger_mod
from glowfin.utils.logger import configure_logging, get_logger


@pytest.fixture(autouse=True)
def reset_logger(monkeypatch):
    base = logging.getLogger(logger_mod._ROOT_NAME)
    base.handlers.clear()
    monkeypatch.setattr(logger_mod, "_configured", False)
    yield
    base.handlers.clear()


def test_logs_go_to_stderr_not_stdout(capsys):
    configure_logging(force=True)
    get_logger("test").warning("hello stderr")

    captured = capsys.readouterr()

    assert "hello stderr" in captured.err
    assert "hello stderr" not in captured.out


def test_configure_loggin_force_leaves_one_handler():
    configure_logging(force=True)
    configure_logging(force=True)
    base = logging.getLogger(logger_mod._ROOT_NAME)
    assert len(base.handlers) == 1


def test_level_casing_and_fallback():
    configure_logging(level="debug", force=True)
    assert logging.getLogger(logger_mod._ROOT_NAME).level == logging.DEBUG

    configure_logging(level="unknown_level", force=True)
    assert logging.getLogger(logger_mod._ROOT_NAME).level == logging.INFO


def test_logger_naming():
    assert get_logger("x").name == "glowfin.x"
    assert get_logger().name == "glowfin"


def test_no_root_propagation():
    configure_logging(force=True)
    assert logging.getLogger(logger_mod._ROOT_NAME).propagate is False

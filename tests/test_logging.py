"""Logging must accept what operators write and must not fill the disk."""

import logging

import pytest

import lyra.logging_config as logging_config
import lyra.main as main_module


@pytest.fixture
def seen_levels(monkeypatch):
    """Run ``main`` up to the point where the configuration is validated."""
    levels = []

    def refuse(cls):
        raise ValueError("stop here")

    monkeypatch.setattr(main_module, "setup_logging", levels.append)
    monkeypatch.setattr(main_module.Config, "validate", classmethod(refuse))
    return levels


def test_a_lower_case_log_level_from_the_environment_is_accepted(monkeypatch, seen_levels):
    monkeypatch.setattr(main_module.Config, "LOG_LEVEL", "info")
    monkeypatch.setattr("sys.argv", ["lyra"])

    main_module.main()

    assert seen_levels == ["INFO"]


def test_a_lower_case_log_level_argument_is_accepted(monkeypatch, seen_levels):
    monkeypatch.setattr("sys.argv", ["lyra", "--log-level", "debug"])

    main_module.main()

    assert seen_levels == ["DEBUG"]


def test_an_unknown_log_level_from_the_environment_is_named(monkeypatch, seen_levels, capsys):
    """argparse does not check a default against ``choices``, so this reached getattr."""
    monkeypatch.setattr(main_module.Config, "LOG_LEVEL", "verbose")
    monkeypatch.setattr("sys.argv", ["lyra"])

    with pytest.raises(SystemExit) as stopped:
        main_module.main()

    assert stopped.value.code == 2
    assert "LOG_LEVEL" in capsys.readouterr().err


def test_the_log_file_is_rotated(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_config, "MAX_LOG_BYTES", 1000, raising=False)
    monkeypatch.setattr(logging_config, "LOG_BACKUPS", 2, raising=False)
    logger = logging_config.setup_logger(
        "lyra-rotation-test", log_file=str(tmp_path / "lyra.log")
    )
    try:
        for number in range(200):
            logger.info("message %d", number)
    finally:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)
        logging.getLogger("lyra-rotation-test").setLevel(logging.NOTSET)

    files = sorted(path.name for path in tmp_path.iterdir())
    assert files == ["lyra.log", "lyra.log.1", "lyra.log.2"]
    assert all(path.stat().st_size <= 1000 for path in tmp_path.iterdir())

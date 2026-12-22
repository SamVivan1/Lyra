"""``docker-compose.yml`` must not overrule the operator's ``.env``."""

import re
from pathlib import Path

COMPOSE = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8")


def test_tunables_come_from_the_env_file():
    """``environment`` wins over ``env_file``, so a value here cannot be changed in .env."""
    for name in ("MAX_ARTISTS_PER_RUN", "FALLBACK_HOURS"):
        assert not re.search(rf"^\s*-\s*{name}=", COMPOSE, re.MULTILINE)


def test_every_host_path_can_be_overridden():
    mounts = re.findall(r"^\s*-\s*(\S+:/\S+|\$\{\S+)$", COMPOSE, re.MULTILINE)

    assert mounts
    assert [mount for mount in mounts if mount.startswith("/")] == []

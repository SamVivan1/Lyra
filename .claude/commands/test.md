Run the same checks as CI and report every failure with its output:

1. `pytest --cov=lyra.database --cov-fail-under=70`
2. `ruff check src tests`
3. `mypy src`

The suite targets Linux. On Windows, run it in a `python:3.11-slim` container with the repository mounted read-only and copied inside.

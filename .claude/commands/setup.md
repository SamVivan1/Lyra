Set up a development environment for Lyra:

1. Create a virtual environment in `.venv` if there is none, and activate it.
2. Run `pip install -e ".[dev]"`.
3. If `.env` does not exist, copy `.env.example` to `.env` and ask the user to fill in the credentials. Never write credentials yourself.
4. Run `/test`.

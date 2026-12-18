# CLAUDE.md

Commit and push to `main` unless the owner says otherwise; no feature branches or pull requests unless asked. Commits carry no attribution lines.

## Tests

The tests import the installed package, not `src/`, so run them in this repo's own venv with an editable install (the shared `E:\SignalTimer_dev\venv` has a plain install and would test that copy instead). On this PC, from the repo root:

```
py -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest -n 2
```

Use at most 2 workers on this PC; the full suite takes about 15 minutes that way. CI runs the same tests (`pytest -n auto`) on every push to `main` that touches `src/`, `tests/` or `pyproject.toml`.

## How SignalTimer uses this package

The SignalTimer app (`E:\SignalTimer_dev\props\app`) pins atspm by commit hash in both `requirements.txt` and `requirements-linux.txt` (`atspm @ https://github.com/ShawnStrasser/atspm/archive/<full hash>.tar.gz`), and Railway deploys whatever the app pins. So:

- Keep each change in `docs/CHANGELOG.md` under "Unreleased" as you make it.
- A body of work gets one version bump (`pyproject.toml` and `src/*/__init__.py` `__version__`), not one per commit.
- Before pushing, install the working tree into the app's environment and run the app's tests with it; push only when all the work is done and those pass. Then update both app pins to the new commit hash.
- The owner publishes to PyPI: creating a GitHub release runs the workflow that builds and uploads it. Do not publish or create releases yourself.

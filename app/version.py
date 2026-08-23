from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def app_version() -> str:
    """The packaged version from the repo VERSION file.

    Cached: this is read on every page render (cache-busting query strings and
    the update-check footer), and the file cannot change inside a running
    image — releases ship a new image, which is a new process.
    """
    version_file = Path(__file__).resolve().parent.parent / "VERSION"
    return version_file.read_text().strip() if version_file.exists() else "0.0.0"

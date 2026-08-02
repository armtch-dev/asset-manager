from pathlib import Path


def app_version() -> str:
    version_file = Path(__file__).resolve().parent.parent / "VERSION"
    return version_file.read_text().strip() if version_file.exists() else "0.0.0"

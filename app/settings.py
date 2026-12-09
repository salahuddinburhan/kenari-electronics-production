"""Shared local configuration for the project's command-line entry points."""
import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def load_project_env(path=PROJECT_ROOT / ".env"):
    """Load one KEY=value per line, keeping any values already set by the caller."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return

    for number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not key.isascii() or not key.isidentifier():
            raise ValueError(f"{path.name} line {number} needs a KEY=value assignment.")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[0] != value[-1]:
                raise ValueError(f"{path.name} line {number} has an unclosed quoted value.")
            value = value[1:-1]
        os.environ.setdefault(key, value)


def project_path(value):
    """Resolve project-relative settings consistently from any working directory."""
    return PROJECT_ROOT / Path(value).expanduser()


def simulator_url():
    return os.getenv("SIM_URL") or f"http://127.0.0.1:{os.getenv('SIM_PORT', '8090')}"


def simulator_http_timeout(default=15):
    return float(os.getenv("SIM_HTTP_TIMEOUT", default))

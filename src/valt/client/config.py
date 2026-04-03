"""Config loading and persistence for the Valt client."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def _config_dir() -> Path:
    """Resolve config directory honoring XDG_CONFIG_HOME."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "valt"
    return Path.home() / ".config" / "valt"


def default_config_path() -> Path:
    """Return the default config file path."""
    return _config_dir() / "config.json"


def load_config(path: str | None = None) -> dict[str, str]:
    """Load config from JSON file.

    Returns a dict with ``api_key`` and ``server_url``.
    """
    config_path = Path(path) if path else default_config_path()
    if not config_path.exists():
        raise FileNotFoundError(
            f"Valt config not found at {config_path}. Run 'valt init' to set up."
        )
    with config_path.open() as f:
        return json.load(f)  # type: ignore[no-any-return]


def save_config(config: dict[str, str], path: str | None = None) -> None:
    """Save config atomically with restricted permissions (0600)."""
    config_path = Path(path) if path else default_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=config_path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(config, f, indent=2)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, config_path)
    except Exception:
        os.unlink(tmp_path)
        raise

"""Kill switch: a KILL file in the working directory (or a Telegram command
that creates it) halts all new orders immediately."""

from __future__ import annotations

from pathlib import Path

import structlog

log = structlog.get_logger(__name__)


def kill_switch_active(base_dir: Path | str = ".", kill_file: str = "KILL") -> bool:
    active = (Path(base_dir) / kill_file).exists()
    if active:
        log.warning("kill_switch_active", file=str(Path(base_dir) / kill_file))
    return active


def engage(base_dir: Path | str = ".", kill_file: str = "KILL", reason: str = "") -> Path:
    path = Path(base_dir) / kill_file
    path.write_text(reason or "engaged\n")
    log.warning("kill_switch_engaged", file=str(path), reason=reason)
    return path


def release(base_dir: Path | str = ".", kill_file: str = "KILL") -> bool:
    path = Path(base_dir) / kill_file
    if path.exists():
        path.unlink()
        log.warning("kill_switch_released", file=str(path))
        return True
    return False

"""JSON files shared by the bot's settings stores."""

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)


def _read_json(path: Path) -> dict | None:
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return data


async def read_json(path: Path) -> dict | None:
    return await asyncio.to_thread(_read_json, path)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = stream.name
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                log.warning("Could not remove temporary settings file %s", temporary)


async def write_json(path: Path, data: dict) -> None:
    """Hold the store lock from snapshot creation through publication after this await."""
    write = asyncio.get_running_loop().run_in_executor(None, _write_json, path, data)
    # Cancelling an await can't stop a running file replacement. Keep the lock
    # until it finishes, then allow the caller to publish before its next await.
    cancelled = False
    try:
        while not write.done():
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                cancelled = True
        write.result()
    finally:
        if cancelled:
            task = asyncio.current_task()
            task.uncancel()
            task.cancel()

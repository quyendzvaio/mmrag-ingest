from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class NativeCoreUnavailable(RuntimeError):
    pass


class NativeCoreBridge:
    """Small compatibility seam around the Rust control plane.

    The bridge deliberately exposes complete commands instead of per-node or per-vector
    functions, keeping Python/Rust crossings coarse grained.
    """

    def __init__(self, config_path: str | Path):
        self.config_path = str(Path(config_path).resolve())
        try:
            from . import _native
        except ImportError as exc:
            raise NativeCoreUnavailable(
                "Rust core is not installed; run `uv sync --locked` or use runtime.core=python"
            ) from exc
        self._native = _native

    @property
    def version(self) -> str:
        return str(self._native.CORE_VERSION)

    def call(
        self,
        command: str,
        argument: str | None = None,
        *,
        pull_models: bool = False,
    ) -> dict[str, Any]:
        payload = self._native.native_command(self.config_path, command, argument, pull_models)
        return json.loads(payload)

    def search(self, query: str, tree_ids: tuple[str, ...], limit: int) -> list[dict[str, Any]]:
        payload = self._native.native_search(self.config_path, query, list(tree_ids), limit)
        return list(json.loads(payload)["results"])

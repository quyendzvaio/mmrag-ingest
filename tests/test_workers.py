from __future__ import annotations

import asyncio
import os
import stat
import struct
from pathlib import Path

import pytest

msgpack = pytest.importorskip("msgpack")

from mmrag_ingest.workers import PROTOCOL_VERSION, WorkerServer


async def _request(socket: Path, payload: dict) -> dict:
    reader, writer = await asyncio.open_unix_connection(str(socket))
    body = msgpack.packb(payload, use_bin_type=True)
    writer.write(struct.pack(">I", len(body)) + body)
    await writer.drain()
    size = struct.unpack(">I", await reader.readexactly(4))[0]
    response = msgpack.unpackb(await reader.readexactly(size), raw=False)
    writer.close()
    await writer.wait_closed()
    return response


@pytest.mark.asyncio
async def test_worker_socket_is_private_and_rejects_paths_outside_cas(tmp_path: Path) -> None:
    cas = tmp_path / "objects"
    output = tmp_path / "worker-output"
    cas.mkdir()
    config = tmp_path / "site.yaml"
    config.write_text("site_id: fixture\n", encoding="utf-8")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not-an-image")
    socket = tmp_path / "ml.sock"
    server = WorkerServer("ml", socket, cas, output, config)
    task = asyncio.create_task(server.run())
    try:
        for _ in range(100):
            if socket.exists():
                break
            await asyncio.sleep(0.01)
        assert socket.exists()
        assert stat.S_IMODE(os.stat(socket).st_mode) == 0o600
        response = await _request(
            socket,
            {
                "protocol_version": PROTOCOL_VERSION,
                "job_id": "path-check",
                "operation": "image.ocr",
                "input_hash": "abc",
                "artifact_path": str(outside),
                "processor_id": "rapidocr",
                "model_version": "v1",
                "prompt_version": "",
                "options": {},
            },
        )
        assert response["ok"] is False
        assert response["error_code"] == "path_outside_cas"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

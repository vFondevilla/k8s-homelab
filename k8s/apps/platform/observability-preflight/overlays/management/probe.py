"""Bounded storage check for a new, dedicated observability test PVC."""

import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time

BLOCK = b"otel-iscsi-preflight\n" * 4096
BLOCKS = 832  # About 65 MiB; never fill the 1 GiB test volume.
SYNCS = 256


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


def write(directory, node):
    directory.mkdir(exist_ok=True)
    # An Argo resync can rerun the hook. Reuse only a fully verified earlier
    # probe from this writer; never overwrite existing bytes or measurements.
    if any(directory.iterdir()):
        if {p.name for p in directory.iterdir()} != {"data.bin", "sync.bin", "manifest.json"}:
            raise ValueError("probe directory contains unrecognized files")
        result = verify(directory)
        if result["writer_node"] != node:
            raise ValueError("existing probe belongs to another writer")
        return {"phase": "write", "reused": True, **result}
    data = directory / "data.bin"
    started = time.monotonic()
    with data.open("xb") as stream:
        for _ in range(BLOCKS):
            stream.write(BLOCK)
        stream.flush()
        os.fsync(stream.fileno())
    throughput = data.stat().st_size / (time.monotonic() - started)
    latencies = []
    with (directory / "sync.bin").open("xb", buffering=0) as stream:
        for _ in range(SYNCS):
            started = time.monotonic()
            stream.write(BLOCK[:4096])
            os.fsync(stream.fileno())
            latencies.append((time.monotonic() - started) * 1000)
    fs = os.statvfs(directory)
    result = {
        "schema": 1,
        "writer_node": node,
        "bytes": data.stat().st_size,
        "sha256": digest(data),
        "sync_bytes": SYNCS * 4096,
        "sync_sha256": digest(directory / "sync.bin"),
        "fsync_samples": SYNCS,
        "fsync_ms_median": round(statistics.median(latencies), 3),
        "fsync_ms_p99": round(sorted(latencies)[int(SYNCS * 0.99)], 3),
        "write_mib_per_second": round(throughput / 1024**2, 2),
        "filesystem_bytes": fs.f_blocks * fs.f_frsize,
        "filesystem_available_bytes": fs.f_bavail * fs.f_frsize,
    }
    with (directory / "manifest.json").open("x") as stream:
        json.dump(result, stream)
        stream.flush()
        os.fsync(stream.fileno())
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return {"phase": "write", **result}


def verify(directory):
    result = json.loads((directory / "manifest.json").read_text())
    if result.get("schema") != 1 or result.get("bytes") != len(BLOCK) * BLOCKS or result.get("sync_bytes") != SYNCS * 4096:
        raise ValueError("unrecognized probe manifest")
    for filename, size_key, hash_key in [
        ("data.bin", "bytes", "sha256"),
        ("sync.bin", "sync_bytes", "sync_sha256"),
    ]:
        data = directory / filename
        if data.stat().st_size != result[size_key] or digest(data) != result[hash_key]:
            raise ValueError("persistent data verification failed")
    return result


def read(directory, node):
    result = verify(directory)
    if result.get("writer_node") == node:
        raise ValueError("readback requires a different node")
    return {"phase": "readback", "reader_node": node, "verified": True, **result}


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in {"read", "write"}:
        raise ValueError("expected read|write and probe directory")
    node = os.environ.get("NODE_NAME")
    if not node:
        raise ValueError("NODE_NAME is required")
    action = write if sys.argv[1] == "write" else read
    print(json.dumps(action(Path(sys.argv[2]), node)), flush=True)


if __name__ == "__main__":
    main()

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROBE = Path(__file__).resolve().parents[1] / "overlays/management/probe.py"


class StorageProbeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "probe"

    def run_probe(self, action, node):
        env = os.environ.copy()
        env["NODE_NAME"] = node
        return subprocess.run(
            [sys.executable, "-B", str(PROBE), action, str(self.directory)],
            env=env, capture_output=True, text=True, timeout=30,
        )

    def write(self):
        result = self.run_probe("write", "writer")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_new_process_reads_persisted_bytes(self):
        written = self.write()
        read = self.run_probe("read", "reader")
        self.assertEqual(read.returncode, 0, read.stderr)
        result = json.loads(read.stdout)
        self.assertTrue(result["verified"])
        self.assertEqual(result["sha256"], written["sha256"])
        self.assertEqual(result["fsync_samples"], 256)
        self.assertGreater(result["bytes"], 60 * 1024**2)

    def test_refuses_to_overwrite_existing_files(self):
        self.directory.mkdir()
        sentinel = self.directory / "existing-database"
        sentinel.write_bytes(b"preserve this data")
        result = self.run_probe("write", "writer")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(sentinel.read_bytes(), b"preserve this data")
        self.assertEqual(list(self.directory.iterdir()), [sentinel])

    def test_same_node_does_not_pass_handoff(self):
        self.write()
        self.assertNotEqual(self.run_probe("read", "writer").returncode, 0)

    def test_repeated_hook_preserves_original_data_and_measurement(self):
        original = self.write()
        before = {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in self.directory.iterdir()}
        repeated = self.run_probe("write", "writer")
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        result = json.loads(repeated.stdout)
        self.assertTrue(result.pop("reused"))
        self.assertEqual(result, original)
        self.assertEqual(before, {p.name: (p.stat().st_ino, p.stat().st_mtime_ns) for p in self.directory.iterdir()})

    def test_repeated_hook_refuses_corrupted_existing_probe(self):
        self.write()
        with (self.directory / "data.bin").open("r+b") as stream:
            stream.write(b"corrupt")
        self.assertNotEqual(self.run_probe("write", "writer").returncode, 0)

    def test_corrupted_bulk_data_fails_readback(self):
        self.write()
        with (self.directory / "data.bin").open("r+b") as stream:
            stream.write(b"corrupt")
        self.assertNotEqual(self.run_probe("read", "reader").returncode, 0)

    def test_corrupted_synchronous_data_fails_readback(self):
        self.write()
        with (self.directory / "sync.bin").open("r+b") as stream:
            stream.write(b"corrupt")
        self.assertNotEqual(self.run_probe("read", "reader").returncode, 0)

    def test_missing_data_does_not_pass(self):
        self.assertNotEqual(self.run_probe("read", "reader").returncode, 0)


if __name__ == "__main__":
    unittest.main()

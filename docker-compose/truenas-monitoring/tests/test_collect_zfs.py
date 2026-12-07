import fcntl
import importlib.util
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "collect-zfs.py"
FIXTURES = HERE / "fixtures"
spec = importlib.util.spec_from_file_location("collect_zfs", SCRIPT)
collect_zfs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collect_zfs)

SAMPLE_RE = re.compile(r"^([A-Za-z_:][A-Za-z0-9_:]*)(\{[^}]*\})? (\S+)$")

POOL_FIXTURE = {
    "flash": ("3985729650688", "501552807936", "3484176842752", "1"),
    "SSD": ("497436930048", "178257612800", "319179317248", "1"),
    "main_pool": ("53904933822464", "23622320111616", "30282613710848", "1"),
}
DATASET_FIXTURE = {
    "flash": ("472446402560", "1627588246336", "8589934592", None, None),
    "SSD": ("171798691840", "312609054720", "21474836480", None, None),
    "main_pool": ("23058430092160", "20883364388864", "107374182400", None, None),
    "flash/democratic-csi/control-plane/iscsi": (
        "32212254720", "1627588246336", "0", "1099511627776", None),
    "flash/democratic-csi/control-plane/nfs": (
        "10737418240", "1627588246336", "0", None, None),
    "flash/democratic-csi/workload/iscsi": (
        "21474836480", "1627588246336", "0", None, "2199023255552"),
    "flash/democratic-csi/workload/nfs": (
        "5368709120", "1627588246336", "0", "1099511627776", "549755813888"),
}
VDEV_FIXTURE = {
    ("flash", "sda"): ("5", "2", "9"),
    ("flash", "sdb"): ("0", "0", "0"),
    ("flash", "sdc"): ("0", "0", "0"),
    ("flash", "sdd"): ("0", "0", "0"),
    ("flash", "sde"): ("0", "0", "0"),
    ("SSD", "sda"): ("12", "0", "3"),
    ("main_pool", "nvme1n1"): ("0", "0", "0"),
    ("main_pool", "nvme2n1"): ("4", "1", "0"),
}


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def parse_samples(text):
    samples = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        match = SAMPLE_RE.match(line)
        if match is None:
            raise AssertionError(f"unparsable sample line: {line!r}")
        samples[(match.group(1), match.group(2) or "")] = match.group(3)
    return samples


def expected_pool_samples(pools=POOL_FIXTURE):
    expected = {}
    for pool, (size, alloc, free, healthy) in pools.items():
        labels = f'{{pool="{pool}"}}'
        expected[("truenas_pool_size_bytes", labels)] = size
        expected[("truenas_pool_allocated_bytes", labels)] = alloc
        expected[("truenas_pool_free_bytes", labels)] = free
        expected[("truenas_pool_healthy", labels)] = healthy
    return expected


def expected_dataset_samples(datasets=DATASET_FIXTURE):
    expected = {}
    for name, (used, avail, snaps, quota, refquota) in datasets.items():
        pool = name.split("/")[0]
        labels = f'{{pool="{pool}",dataset="{name}"}}'
        expected[("truenas_dataset_used_bytes", labels)] = used
        expected[("truenas_dataset_available_bytes", labels)] = avail
        expected[("truenas_dataset_used_by_snapshots_bytes", labels)] = snaps
        if quota is not None:
            expected[("truenas_dataset_quota_bytes", labels)] = quota
        if refquota is not None:
            expected[("truenas_dataset_refquota_bytes", labels)] = refquota
    return expected


def expected_vdev_samples(vdevs=VDEV_FIXTURE):
    expected = {}
    for (pool, vdev), (read, write, checksum) in vdevs.items():
        for kind, count in (("read", read), ("write", write), ("checksum", checksum)):
            labels = f'{{pool="{pool}",vdev="{vdev}",kind="{kind}"}}'
            expected[("truenas_vdev_errors", labels)] = count
    return expected


def fake_runner(responses, calls=None):
    def run(argv, timeout=collect_zfs.COMMAND_TIMEOUT_SECONDS):
        if calls is not None:
            calls.append((list(argv), timeout))
        response = responses[" ".join(argv[:2])]
        if isinstance(response, BaseException):
            raise response
        return subprocess.CompletedProcess(argv, *response)
    return run


def run_sampler(directory, responses, now=1765123456):
    calls = []
    with mock.patch.object(collect_zfs, "run_command", fake_runner(responses, calls)), \
            mock.patch.object(collect_zfs.time, "time", return_value=now):
        code = collect_zfs.main(["--output-dir", str(directory)])
    path = directory / collect_zfs.OUTPUT_FILENAME
    text = path.read_text(encoding="utf-8") if path.exists() else None
    return code, text, calls


def normal_responses():
    return {
        "zpool list": (0, fixture("zpool_list_ok.txt")),
        "zfs list": (0, fixture("zfs_list_ok.txt")),
        "zpool status": (0, fixture("zpool_status_ok.json")),
    }


class CollectZfsTests(unittest.TestCase):
    def test_normal_path_publishes_exact_sample_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            code, text, _ = run_sampler(directory, normal_responses())
            self.assertEqual(code, 0)
            expected = {}
            expected.update(expected_pool_samples())
            expected.update(expected_dataset_samples())
            expected.update(expected_vdev_samples())
            expected[("truenas_pool_scan_progress_ratio", '{pool="flash",function="scrub"}')] = "0.25"
            expected[("truenas_zfs_collection_success", "")] = "1"
            expected[("truenas_zfs_last_success_timestamp_seconds", "")] = "1765123456"
            self.assertEqual(parse_samples(text), expected)
            self.assertIn("# HELP truenas_zfs_collection_success", text)
            self.assertIn("# TYPE truenas_pool_free_bytes gauge", text)
            self.assertTrue(text.endswith("\n"))
            self.assertEqual(
                sorted(p.name for p in directory.iterdir()),
                sorted([collect_zfs.OUTPUT_FILENAME, collect_zfs.LOCK_FILENAME]),
            )

    def test_internal_vdev_errors_are_not_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _, text, _ = run_sampler(directory, normal_responses())
            samples = parse_samples(text)
            for pool, vdev in (("flash", "flash"), ("flash", "raidz2-0"),
                               ("SSD", "SSD"), ("main_pool", "main_pool"),
                               ("main_pool", "raidz1-0")):
                for kind in ("read", "write", "checksum"):
                    labels = f'{{pool="{pool}",vdev="{vdev}",kind="{kind}"}}'
                    self.assertNotIn(("truenas_vdev_errors", labels), samples)

    def test_commands_are_bounded_and_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _, _, calls = run_sampler(directory, normal_responses())
            self.assertEqual([argv for argv, _ in calls], [
                ["zpool", "list", "-Hp", "-o", "name,size,alloc,free,health"],
                ["zfs", "list", "-Hp", "-o", "name,used,available,usedbysnapshots,quota,refquota",
                 "flash", "SSD", "main_pool",
                 "flash/democratic-csi/control-plane/iscsi",
                 "flash/democratic-csi/control-plane/nfs",
                 "flash/democratic-csi/workload/iscsi",
                 "flash/democratic-csi/workload/nfs"],
                ["zpool", "status", "-j", "--json-int"],
            ])
            self.assertTrue(all(timeout == 10 for _, timeout in calls))

    def test_run_command_bounds_timeout_and_captures_output(self):
        with mock.patch.object(collect_zfs.subprocess, "run") as run:
            collect_zfs.run_command(["zpool", "list"])
        run.assert_called_once_with(
            ["zpool", "list"], capture_output=True, text=True,
            timeout=collect_zfs.COMMAND_TIMEOUT_SECONDS, check=False,
        )

    def test_missing_optional_csi_parents_publish_no_series(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = normal_responses()
            responses["zfs list"] = (1, fixture("zfs_list_missing_optional.txt"))
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 0)
            samples = parse_samples(text)
            self.assertEqual(samples[("truenas_zfs_collection_success", "")], "1")
            self.assertIn(
                ("truenas_dataset_available_bytes", '{pool="flash",dataset="flash"}'),
                samples,
            )
            for name in collect_zfs.CSI_PARENTS:
                pool = name.split("/")[0]
                for metric in ("truenas_dataset_used_bytes",
                               "truenas_dataset_available_bytes",
                               "truenas_dataset_used_by_snapshots_bytes"):
                    labels = f'{{pool="{pool}",dataset="{name}"}}'
                    self.assertNotIn((metric, labels), samples)

    def test_core_failure_withdraws_capacity_and_keeps_last_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            previous = (
                "# HELP truenas_pool_free_bytes Physical bytes free within the pool.\n"
                "# TYPE truenas_pool_free_bytes gauge\n"
                'truenas_pool_free_bytes{pool="flash"} 3484176842752\n'
                "# HELP truenas_zfs_collection_success One when the last collection succeeded, otherwise zero.\n"
                "# TYPE truenas_zfs_collection_success gauge\n"
                "truenas_zfs_collection_success 1\n"
                "truenas_zfs_last_success_timestamp_seconds 1765000000\n"
            )
            (directory / collect_zfs.OUTPUT_FILENAME).write_text(previous, encoding="utf-8")
            responses = {
                "zpool list": (
                    1, "",
                    "cannot import 'flash': one or more devices is currently unavailable\n",
                ),
                "zfs list": (1, ""),
                "zpool status": (0, "{}"),
            }
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 1)
            self.assertEqual(parse_samples(text), {
                ("truenas_zfs_collection_success", ""): "0",
                ("truenas_zfs_last_success_timestamp_seconds", ""): "1765000000",
            })

    def test_first_run_failure_has_no_timestamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = {
                "zpool list": FileNotFoundError(2, "No such file or directory"),
                "zfs list": (0, ""),
                "zpool status": (0, "{}"),
            }
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 1)
            self.assertEqual(parse_samples(text), {
                ("truenas_zfs_collection_success", ""): "0",
            })
            self.assertNotIn("truenas_zfs_last_success_timestamp_seconds", text)

    def test_command_timeout_is_a_core_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = {
                "zpool list": subprocess.TimeoutExpired(cmd=["zpool", "list"], timeout=10),
                "zfs list": (0, fixture("zfs_list_ok.txt")),
                "zpool status": (0, "{}"),
            }
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 1)
            self.assertEqual(parse_samples(text), {
                ("truenas_zfs_collection_success", ""): "0",
            })

    def test_missing_pool_is_a_core_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = normal_responses()
            responses["zpool list"] = (1, fixture("zpool_list_missing_pool.txt"))
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 1)
            self.assertEqual(parse_samples(text), {
                ("truenas_zfs_collection_success", ""): "0",
            })

    def test_command_error_with_partial_output_is_a_core_failure(self):
        for key in ("zpool list", "zfs list"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                responses = normal_responses()
                responses[key] = (2, responses[key][1])
                code, text, _ = run_sampler(Path(tmp), responses)
                self.assertEqual(code, 1)
                self.assertEqual(parse_samples(text), {("truenas_zfs_collection_success", ""): "0"})

    def test_status_timeout_leaves_gap_but_keeps_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = normal_responses()
            responses["zpool status"] = subprocess.TimeoutExpired(
                cmd=["zpool", "status"], timeout=10)
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 0)
            samples = parse_samples(text)
            self.assertEqual(samples[("truenas_zfs_collection_success", "")], "1")
            self.assertEqual(samples[("truenas_pool_free_bytes", '{pool="flash"}')],
                             "3484176842752")
            self.assertFalse(any(name.startswith("truenas_vdev_errors")
                                 for name, _ in samples))
            self.assertFalse(any(name.startswith("truenas_pool_scan_progress_ratio")
                                 for name, _ in samples))

    def test_invalid_status_json_leaves_gap_but_keeps_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = normal_responses()
            responses["zpool status"] = (0, "{not json")
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 0)
            samples = parse_samples(text)
            self.assertEqual(samples[("truenas_zfs_collection_success", "")], "1")
            self.assertIn(("truenas_dataset_used_bytes",
                           '{pool="flash",dataset="flash"}'), samples)
            self.assertFalse(any(name.startswith("truenas_vdev_errors")
                                 for name, _ in samples))

    def test_degraded_pool_reports_unhealthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = normal_responses()
            responses["zpool list"] = (0, fixture("zpool_list_degraded.txt"))
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 0)
            samples = parse_samples(text)
            self.assertEqual(samples[("truenas_pool_healthy", '{pool="flash"}')], "0")
            self.assertEqual(samples[("truenas_pool_healthy", '{pool="SSD"}')], "1")
            self.assertEqual(samples[("truenas_pool_healthy", '{pool="main_pool"}')], "1")

    def test_output_outside_allowlist_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            responses = normal_responses()
            responses["zpool list"] = (
                0, "tank\t100\t50\t50\tONLINE\n" + fixture("zpool_list_ok.txt"))
            responses["zfs list"] = (
                0, "tank/data\t1\t2\t0\tnone\tnone\n" + fixture("zfs_list_ok.txt"))
            code, text, _ = run_sampler(directory, responses)
            self.assertEqual(code, 0)
            samples = parse_samples(text)
            self.assertFalse(any('pool="tank"' in labels for _, labels in samples))
            self.assertEqual(samples[("truenas_zfs_collection_success", "")], "1")

    def test_overlapping_run_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            lock_fd = os.open(str(directory / collect_zfs.LOCK_FILENAME),
                              os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                code, text, calls = run_sampler(directory, normal_responses())
                self.assertEqual(code, 0)
                self.assertEqual(calls, [])
                self.assertIsNone(text)
            finally:
                os.close(lock_fd)

    def test_failed_publish_leaves_no_temp_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / collect_zfs.OUTPUT_FILENAME).mkdir()
            with self.assertRaises(OSError):
                run_sampler(directory, normal_responses())
            self.assertEqual(
                sorted(p.name for p in directory.iterdir()),
                sorted([collect_zfs.OUTPUT_FILENAME, collect_zfs.LOCK_FILENAME]),
            )

    def test_published_textfile_is_readable_by_exporter_after_each_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / collect_zfs.OUTPUT_FILENAME
            previous_umask = os.umask(0o077)
            try:
                for _ in range(2):
                    run_sampler(directory, normal_responses())
                    self.assertEqual(path.stat().st_mode & 0o777, 0o644)
                    path.chmod(0o600)
            finally:
                os.umask(previous_umask)


class CollectStatusTests(unittest.TestCase):
    def test_resilver_with_valid_denominator_publishes_ratio(self):
        payload = {"pools": {"flash": {"scan_stats": {
            "function": "RESILVER", "state": "SCANNING",
            "to_examine": 1000, "skipped": 200, "issued": 200, "examined": 900,
        }}}}
        _, scan = collect_zfs.collect_status(payload)
        self.assertEqual(scan, [("flash", "resilver", 0.25)])

    def test_invalid_denominator_is_a_gap(self):
        for total, skipped in ((0, 0), (100, 100), (100, 150)):
            payload = {"pools": {"flash": {"scan_stats": {
                "function": "SCRUB", "state": "SCANNING",
                "to_examine": total, "skipped": skipped, "issued": 0,
            }}}}
            _, scan = collect_zfs.collect_status(payload)
            self.assertEqual(scan, [])

    def test_finished_or_unknown_scan_is_a_gap(self):
        for state, function in (("FINISHED", "SCRUB"), ("SCANNING", "NONE"),
                                ("SCANNING", "ERRORSCRUB")):
            payload = {"pools": {"flash": {"scan_stats": {
                "function": function, "state": state,
                "to_examine": 100, "skipped": 0, "issued": 50,
            }}}}
            _, scan = collect_zfs.collect_status(payload)
            self.assertEqual(scan, [], (function, state))

    def test_non_dict_sections_are_skipped(self):
        payload = {"pools": {"flash": {"vdevs": "oops", "scan_stats": []}}}
        self.assertEqual(collect_zfs.collect_status(payload), ([], []))
        self.assertEqual(collect_zfs.collect_status({"pools": []}), ([], []))
        self.assertEqual(collect_zfs.collect_status(None), ([], []))

    def test_vdev_label_falls_back_to_section_key(self):
        payload = {"pools": {"SSD": {"vdevs": {"SSD": {
            "vdev_type": "root",
            "read_errors": 0, "write_errors": 0, "checksum_errors": 0,
            "vdevs": {"12345678901234567890": {
                "read_errors": 2, "write_errors": 0, "checksum_errors": 1,
            }},
        }}}}}
        errors, _ = collect_zfs.collect_status(payload)
        self.assertEqual(errors, [
            ("SSD", "12345678901234567890", "read", 2),
            ("SSD", "12345678901234567890", "write", 0),
            ("SSD", "12345678901234567890", "checksum", 1),
        ])

    def test_class_sections_are_walked_for_leaves(self):
        payload = {"pools": {"flash": {
            "logs": {"sdl": {"read_errors": 1, "write_errors": 0, "checksum_errors": 0}},
            "special": {"mirror-0": {
                "read_errors": 4, "write_errors": 0, "checksum_errors": 0,
                "vdevs": {"nvme3n1": {
                    "read_errors": 4, "write_errors": 0, "checksum_errors": 0,
                }},
            }},
        }}}
        errors, _ = collect_zfs.collect_status(payload)
        self.assertEqual(errors, [
            ("flash", "sdl", "read", 1),
            ("flash", "sdl", "write", 0),
            ("flash", "sdl", "checksum", 0),
            ("flash", "nvme3n1", "read", 4),
            ("flash", "nvme3n1", "write", 0),
            ("flash", "nvme3n1", "checksum", 0),
        ])


class ParsingTests(unittest.TestCase):
    def test_parse_count_rejects_pretty_printed_values(self):
        for text in ("1.5T", "-5", "", "none", "12 ", "0x10"):
            with self.assertRaises(ValueError, msg=text):
                collect_zfs.parse_count(text)
        self.assertEqual(collect_zfs.parse_count("0"), 0)
        self.assertEqual(collect_zfs.parse_count("3985729650688"), 3985729650688)

    def test_collect_datasets_drops_unlimited_and_malformed_rows(self):
        stdout = (
            "flash\t10\t20\t0\tnone\tnone\n"
            "flash\tbroken\n"
            "tank/data\t1\t2\t3\tnone\tnone\n"
        )
        datasets = collect_zfs.collect_datasets(stdout)
        self.assertEqual(datasets, {
            "flash": {"pool": "flash", "used": 10, "available": 20,
                      "used_by_snapshots": 0},
        })

    def test_label_string_escapes_quotes_and_backslashes(self):
        self.assertEqual(
            collect_zfs.label_string((("pool", 'a"b\\c\nd'),)),
            '{pool="a\\"b\\\\c\\nd"}',
        )
        self.assertEqual(collect_zfs.label_string(()), "")


if __name__ == "__main__":
    unittest.main()

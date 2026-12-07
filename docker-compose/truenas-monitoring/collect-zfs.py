#!/usr/bin/env python3
"""One-shot ZFS sampler publishing Prometheus textfile metrics for the TrueNAS node exporter."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time

POOLS = ("flash", "SSD", "main_pool")
CSI_PARENTS = (
    "flash/democratic-csi/control-plane/iscsi",
    "flash/democratic-csi/control-plane/nfs",
    "flash/democratic-csi/workload/iscsi",
    "flash/democratic-csi/workload/nfs",
)
DATASETS = POOLS + CSI_PARENTS
POOL_PROPERTIES = "name,size,alloc,free,health"
DATASET_PROPERTIES = "name,used,available,usedbysnapshots,quota,refquota"
COMMAND_TIMEOUT_SECONDS = 10
OUTPUT_FILENAME = "truenas-zfs.prom"
LOCK_FILENAME = ".collect-zfs.lock"
SCAN_FUNCTIONS = {"SCRUB": "scrub", "RESILVER": "resilver"}
VDEV_SECTIONS = ("vdevs", "logs", "special", "l2cache", "spares", "dedup")
VDEV_ERROR_KINDS = (
    ("read_errors", "read"),
    ("write_errors", "write"),
    ("checksum_errors", "checksum"),
)
VDEV_KIND_ORDER = {kind: index for index, (_, kind) in enumerate(VDEV_ERROR_KINDS)}
POOL_METRICS = (
    ("truenas_pool_size_bytes", "size"),
    ("truenas_pool_allocated_bytes", "allocated"),
    ("truenas_pool_free_bytes", "free"),
    ("truenas_pool_healthy", "healthy"),
)
DATASET_METRICS = (
    ("truenas_dataset_available_bytes", "available"),
    ("truenas_dataset_used_bytes", "used"),
    ("truenas_dataset_used_by_snapshots_bytes", "used_by_snapshots"),
    ("truenas_dataset_quota_bytes", "quota"),
    ("truenas_dataset_refquota_bytes", "refquota"),
)
METRIC_HELP = {
    "truenas_pool_size_bytes": "Total size of the pool in bytes.",
    "truenas_pool_allocated_bytes": "Bytes allocated within the pool.",
    "truenas_pool_free_bytes": "Physical bytes free within the pool.",
    "truenas_pool_healthy": "One when the pool reports ONLINE, otherwise zero.",
    "truenas_dataset_available_bytes": "Bytes the dataset can still use, from the ZFS available property.",
    "truenas_dataset_used_bytes": "Bytes used by the dataset including its snapshots, from the ZFS used property.",
    "truenas_dataset_used_by_snapshots_bytes": "Bytes used by the dataset's snapshots.",
    "truenas_dataset_quota_bytes": "Finite quota in bytes; unlimited quotas are not exported.",
    "truenas_dataset_refquota_bytes": "Finite refquota in bytes; unlimited refquotas are not exported.",
    "truenas_vdev_errors": "Read, write and checksum error counts of leaf vdevs.",
    "truenas_pool_scan_progress_ratio": "Fraction of an active scrub or resilver completed.",
    "truenas_zfs_collection_success": "One when the last collection succeeded, otherwise zero.",
    "truenas_zfs_last_success_timestamp_seconds": "Unix timestamp of the last successful collection.",
}
LAST_SUCCESS_RE = re.compile(
    r"^truenas_zfs_last_success_timestamp_seconds (\S+)$", re.MULTILINE
)


def run_command(argv, timeout=COMMAND_TIMEOUT_SECONDS):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)


def parse_count(text):
    if not re.fullmatch(r"[0-9]+", text):
        raise ValueError(f"expected a non-negative integer, got {text!r}")
    return int(text)


def pool_of(dataset):
    for pool in POOLS:
        if dataset == pool or dataset.startswith(pool + "/"):
            return pool
    raise ValueError(f"dataset outside the allowlist: {dataset!r}")


def collect_pools(stdout):
    pools = {}
    for line in stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 5 or fields[0] not in POOLS or fields[0] in pools:
            continue
        try:
            pools[fields[0]] = {
                "size": parse_count(fields[1]),
                "allocated": parse_count(fields[2]),
                "free": parse_count(fields[3]),
                "healthy": 1 if fields[4] == "ONLINE" else 0,
            }
        except ValueError:
            continue
    return pools


def collect_datasets(stdout):
    datasets = {}
    for line in stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 6 or fields[0] not in DATASETS or fields[0] in datasets:
            continue
        try:
            entry = {
                "pool": pool_of(fields[0]),
                "used": parse_count(fields[1]),
                "available": parse_count(fields[2]),
                "used_by_snapshots": parse_count(fields[3]),
            }
            for name, text in (("quota", fields[4]), ("refquota", fields[5])):
                if text not in ("0", "none"):
                    entry[name] = parse_count(text)
        except ValueError:
            continue
        datasets[fields[0]] = entry
    return datasets


def iter_leaf_vdevs(section):
    if not isinstance(section, dict):
        return
    for name, vdev in section.items():
        if not isinstance(vdev, dict):
            continue
        children = vdev.get("vdevs")
        if "vdevs" in vdev:
            yield from iter_leaf_vdevs(children)
        elif vdev.get("vdev_type") != "root":
            yield name, vdev


def collect_status(payload):
    vdev_errors = []
    scan_progress = []
    pools = payload.get("pools") if isinstance(payload, dict) else None
    if not isinstance(pools, dict):
        return vdev_errors, scan_progress
    for pool in POOLS:
        entry = pools.get(pool)
        if not isinstance(entry, dict):
            continue
        for section in VDEV_SECTIONS:
            for vdev_name, vdev in iter_leaf_vdevs(entry.get(section)):
                label = vdev.get("name") or vdev_name
                for key, kind in VDEV_ERROR_KINDS:
                    count = vdev.get(key)
                    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                        vdev_errors.append((pool, str(label), kind, count))
        scan = entry.get("scan_stats")
        if not isinstance(scan, dict) or scan.get("state") != "SCANNING":
            continue
        function = SCAN_FUNCTIONS.get(scan.get("function"))
        total, skipped, issued = (scan.get(key) for key in ("to_examine", "skipped", "issued"))
        if function is None or any(type(n) is not int or n < 0 for n in (total, skipped, issued)):
            continue
        # Match the "% done" in zpool status. Examined blocks can still be queued for I/O.
        if total > skipped:
            scan_progress.append((pool, function, issued / (total - skipped)))
    return vdev_errors, scan_progress


def label_string(labels):
    if not labels:
        return ""
    parts = []
    for key, value in labels:
        escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        parts.append(f'{key}="{escaped}"')
    return "{" + ",".join(parts) + "}"


def format_value(value):
    if isinstance(value, float):
        return repr(value)
    return str(value)


def render_text(pools, datasets, vdev_errors, scan_progress, success, last_success):
    lines = []

    def emit(name, samples):
        if not samples:
            return
        lines.append(f"# HELP {name} {METRIC_HELP[name]}")
        lines.append(f"# TYPE {name} gauge")
        for labels, value in samples:
            lines.append(f"{name}{label_string(labels)} {format_value(value)}")

    for metric, field in POOL_METRICS:
        samples = []
        for pool in POOLS:
            if pool in pools:
                samples.append(((("pool", pool),), pools[pool][field]))
        emit(metric, samples)

    for metric, field in DATASET_METRICS:
        samples = []
        for name in DATASETS:
            entry = datasets.get(name)
            if entry is not None and field in entry:
                samples.append(
                    ((("pool", entry["pool"]), ("dataset", name)), entry[field])
                )
        emit(metric, samples)

    ordered_errors = sorted(
        vdev_errors,
        key=lambda item: (POOLS.index(item[0]), item[1], VDEV_KIND_ORDER[item[2]]),
    )
    emit("truenas_vdev_errors", [
        ((("pool", pool), ("vdev", vdev), ("kind", kind)), count)
        for pool, vdev, kind, count in ordered_errors
    ])

    emit("truenas_pool_scan_progress_ratio", [
        ((("pool", pool), ("function", function)), ratio)
        for pool, function, ratio in scan_progress
    ])

    emit("truenas_zfs_collection_success", [((), success)])
    if last_success is not None:
        emit("truenas_zfs_last_success_timestamp_seconds", [((), last_success)])
    return "\n".join(lines) + "\n"


def read_last_success(path):
    try:
        with open(path, encoding="utf-8") as handle:
            match = LAST_SUCCESS_RE.search(handle.read())
    except OSError:
        return None
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def write_atomic(output_dir, filename, text):
    descriptor, temp_path = tempfile.mkstemp(
        prefix=f".{filename}.", suffix=".tmp", dir=output_dir
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            # The NAS cron user and the Node Exporter container have different UIDs.
            os.fchmod(handle.fileno(), 0o644)
            os.fsync(handle.fileno())
        os.replace(temp_path, os.path.join(output_dir, filename))
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def sample():
    try:
        pool_list = run_command(["zpool", "list", "-Hp", "-o", POOL_PROPERTIES])
        pool_list.check_returncode()
        pools = collect_pools(pool_list.stdout)
        dataset_list = run_command(["zfs", "list", "-Hp", "-o", DATASET_PROPERTIES, *DATASETS])
        # zfs list exits 1 if an optional CSI parent is missing, but prints the other rows.
        if dataset_list.returncode not in (0, 1):
            dataset_list.check_returncode()
        datasets = collect_datasets(dataset_list.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"ZFS capacity collection failed: {error}", file=sys.stderr)
        return {}, {}, [], [], False
    core_ok = all(pool in pools for pool in POOLS) and all(
        pool in datasets for pool in POOLS
    )
    vdev_errors, scan_progress = [], []
    if core_ok:
        try:
            status = run_command(["zpool", "status", "-j", "--json-int"])
            status.check_returncode()
            vdev_errors, scan_progress = collect_status(json.loads(status.stdout))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"ZFS status details unavailable: {error}", file=sys.stderr)
    return pools, datasets, vdev_errors, scan_progress, core_ok


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Sample ZFS pools, datasets and status into a Prometheus "
        "textfile for the TrueNAS node exporter."
    )
    parser.add_argument(
        "--output-dir", required=True,
        help="textfile directory that receives the published .prom file",
    )
    args = parser.parse_args(argv)

    output_dir = args.output_dir
    os.makedirs(output_dir, exist_ok=True)
    with open(os.path.join(output_dir, LOCK_FILENAME), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another collect-zfs run is in progress; skipping", file=sys.stderr)
            return 0
        pools, datasets, vdev_errors, scan_progress, core_ok = sample()
        if core_ok:
            success = 1
            last_success = int(time.time())
        else:
            success = 0
            last_success = read_last_success(
                os.path.join(output_dir, OUTPUT_FILENAME)
            )
            pools = {}
            datasets = {}
            vdev_errors = []
            scan_progress = []
        text = render_text(
            pools, datasets, vdev_errors, scan_progress, success, last_success
        )
        write_atomic(output_dir, OUTPUT_FILENAME, text)
    return 0 if core_ok else 1


if __name__ == "__main__":
    sys.exit(main())

"""Copy a single stopped Prometheus TSDB to a new claim, preserving the old claim.

The preparatory pass copies only immutable blocks while Prometheus is running.
The final pass requires the operator to have stopped all writers before invoking it.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid


BLOCK = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').digest()


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def copy_file(source, destination):
    with source.open('rb') as src, destination.open('xb') as dst:
        chunks = 0
        while chunk := src.read(1024 * 1024):
            dst.write(chunk)
            chunks += 1
            if chunks % 16 == 0:
                dst.flush()
                os.fsync(dst.fileno())
                os.posix_fadvise(src.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                os.posix_fadvise(dst.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        dst.flush()
        os.fsync(dst.fileno())


def copy_tree(source, target, verify=True):
    target.mkdir(mode=0o770, exist_ok=True)
    files = 0
    size = 0
    for entry in source.iterdir():
        dest = target / entry.name
        if entry.is_symlink() or dest.exists():
            raise ValueError('unexpected link or existing copy')
        if entry.is_dir():
            count, total = copy_tree(entry, dest, verify)
            files += count
            size += total
        elif stat.S_ISREG(entry.stat().st_mode):
            copy_file(entry, dest)
            if verify and digest(entry) != digest(dest):
                raise ValueError('copy checksum mismatch')
            files += 1
            size += dest.stat().st_size
        else:
            raise ValueError('unexpected nonregular file')
    sync_directory(target)
    return files, size


def verify_tree(source, target):
    source_names = {x.name for x in source.iterdir()}
    target_names = {x.name for x in target.iterdir()}
    if source_names != target_names:
        raise ValueError('directory contents differ')
    for name in source_names:
        a, b = source / name, target / name
        if a.is_symlink() or b.is_symlink():
            raise ValueError('links are unsupported')
        if a.is_dir() and b.is_dir():
            verify_tree(a, b)
        elif not (a.is_file() and b.is_file() and a.stat().st_size == b.stat().st_size and digest(a) == digest(b)):
            raise ValueError('tree checksum mismatch')


def run(action, source, volume, identity):
    if source.resolve() == volume.resolve() or source.stat().st_dev == volume.stat().st_dev:
        raise ValueError('source and destination must be separate mounts')
    marker = volume / '.otel-migration'
    published = volume / 'prometheus-db'
    if published.exists():
        raise ValueError('destination already published')
    if not marker.exists():
        if any(p.name != 'lost+found' for p in volume.iterdir()):
            raise ValueError('destination is not fresh')
        with marker.open('x') as out:
            out.write(identity)
            out.flush()
            os.fsync(out.fileno())
    if marker.read_text() != identity:
        raise ValueError('destination does not belong to this migration')
    cache = volume / 'verified-blocks'
    cache.mkdir(exist_ok=True)
    entries = sorted(source.iterdir())
    blocks = [p for p in entries if BLOCK.fullmatch(p.name)]
    if not blocks or not (source / 'wal').is_dir():
        raise ValueError('source is not the expected TSDB')
    for block in blocks:
        if json.loads((block / 'meta.json').read_text())['ulid'] != block.name:
            raise ValueError('block ID mismatch')
        saved = cache / block.name
        if not saved.exists():
            tmp = cache / (block.name + '.copy')
            if tmp.exists():
                # Keep any interrupted attempt on the target for inspection.
                tmp.rename(cache / (tmp.name + '.partial-' + uuid.uuid4().hex))
            copy_tree(block, tmp)
            tmp.rename(saved)
            sync_directory(cache)
    if action == 'finish':
        incoming = volume / 'verified-tsdb'
        if incoming.exists():
            incoming.rename(volume / ('partial-tsdb-' + uuid.uuid4().hex))
        incoming.mkdir()
        for entry in entries:
            if entry in blocks:
                (cache / entry.name).rename(incoming / entry.name)
            elif entry.is_symlink():
                raise ValueError('unexpected link')
            elif entry.is_dir():
                copy_tree(entry, incoming / entry.name, verify=False)
            elif entry.is_file():
                copy_file(entry, incoming / entry.name)
            else:
                raise ValueError('unexpected nonregular file')
        verify_tree(source, incoming)
        sync_directory(incoming)
        incoming.rename(published)
        sync_directory(volume)
    print(json.dumps({'phase': action, 'blocks': len(blocks), 'published': published.exists()}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['precopy', 'finish'])
    parser.add_argument('source', type=Path)
    parser.add_argument('volume', type=Path)
    parser.add_argument('identity')
    args = parser.parse_args()
    run(args.action, args.source, args.volume, args.identity)

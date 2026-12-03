"""Read Linux container-wide memory use without adding a runtime dependency."""

import sys
from functools import lru_cache
from pathlib import Path, PurePosixPath


@lru_cache(maxsize=1)
def _memory_files():
    if sys.platform != 'linux':
        return ()
    return _cgroup_memory_files(Path('/sys/fs/cgroup'), Path('/proc/self/cgroup'))


def _cgroup_memory_files(root, membership_file):
    try:
        membership = membership_file.read_text(encoding='ascii').splitlines()
    except (OSError, UnicodeError):
        membership = []

    files = []
    for controller, mount, usage, limit in (
        ('', root, 'memory.current', 'memory.max'),
        ('memory', root / 'memory', 'memory.usage_in_bytes', 'memory.limit_in_bytes'),
    ):
        directories = {mount}
        for line in membership:
            parts = line.split(':', 2)
            if len(parts) != 3 or controller not in parts[1].split(','):
                continue
            path = PurePosixPath(parts[2])
            if path.is_absolute() and '..' not in path.parts:
                group = mount.joinpath(*path.parts[1:])
                directories.add(group)
                directories.update(parent for parent in group.parents if mount in parent.parents)
        files.extend((directory / usage, directory / limit) for directory in directories)
    return tuple(files)


def memory_pressure(memory_files=None):
    """Return the tightest cgroup usage/limit pair at or above 80%, if known."""
    if memory_files is None:
        memory_files = _memory_files()
    worst = None
    for usage_file, limit_file in memory_files:
        try:
            usage = int(usage_file.read_text(encoding='ascii'))
            limit = int(limit_file.read_text(encoding='ascii'))
        except (OSError, ValueError):
            # A v2 limit of 'max' is unlimited. Other cgroups may still impose a limit.
            continue
        if usage < 0 or limit <= 0 or usage * 5 < limit * 4:
            continue
        if worst is None or usage * worst[1] > worst[0] * limit:
            worst = usage, limit
    return worst

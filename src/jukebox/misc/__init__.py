import os
import logging
from typing import (Any)


logger = logging.getLogger('jb.misc')


def _is_excluded(path, excluded):
    return any(path == root or path.startswith(root + os.sep)
               for root in excluded)


def recursive_chmod(path, mode_files, mode_dirs, exclude_paths=None):
    """Recursively change folder and file permissions

    mode_files/mode dirs can be given in octal notation e.g. 0o777
    flags from the stats module.

    Paths below *exclude_paths* (absolute paths) are neither visited nor
    changed. Permission failures elsewhere are counted and logged once; the
    walk continues, so an unowned medium cannot abort player initialization.

    Reference: https://docs.python.org/3/library/os.html#os.chmod"""
    if isinstance(exclude_paths, str):
        exclude_paths = [exclude_paths]
    excluded = {
        os.path.normpath(os.path.abspath(excluded_path))
        for excluded_path in (exclude_paths or ())
    }
    failures = 0
    # os.walk will loop through all dirs in dirpath (including top-level dir)
    # filenames are just that: list of filenames for each dir
    for dirpath, dirnames, filenames in os.walk(path, topdown=True):
        normalized = os.path.normpath(os.path.abspath(dirpath))
        if _is_excluded(normalized, excluded):
            dirnames[:] = []
            continue
        dirnames[:] = [
            name for name in dirnames
            if not _is_excluded(
                os.path.normpath(os.path.abspath(
                    os.path.join(dirpath, name))), excluded)
        ]
        try:
            os.chmod(dirpath, mode_dirs)
        except OSError:
            failures += 1
        for filename in filenames:
            try:
                os.chmod(os.path.join(dirpath, filename), mode_files)
            except OSError:
                failures += 1
    if failures:
        logger.warning(
            'Could not change permissions for %d entries under %s',
            failures, path)
    return failures


def flatten(iterable):
    """Flatten all levels of hierarchy in nested iterables"""
    res = []
    try:
        iterator = iter(iterable)
    except TypeError:
        res.append(iterable)
    else:
        for it in iterator:
            res = [*res, *flatten(it)]
    return res


def getattr_hierarchical(obj: Any, name: str) -> Any:
    """Like the builtin getattr, but descends though the hierarchy levels"""
    for sub_name in name.split("."):
        obj = getattr(obj, sub_name)
    return obj

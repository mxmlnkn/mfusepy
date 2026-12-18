#!/usr/bin/env python3

import argparse
import errno
import logging
import stat
import time
from typing import Any, Optional

import mfusepy as fuse


class Context(fuse.Operations):
    'Example filesystem to demonstrate fuse_get_context()'

    @fuse.overrides(fuse.Operations)
    def getattr(self, path: str, fh: Optional[int] = None) -> dict[str, Any]:
        uid, gid, pid = fuse.fuse_get_context()
        if path == '/':
            st: dict[str, Any] = {'st_mode': (stat.S_IFDIR | 0o755), 'st_nlink': 2}
        elif path == '/uid':
            size = len(f'{uid}\n')
            st = {'st_mode': (stat.S_IFREG | 0o444), 'st_size': size}
        elif path == '/gid':
            size = len(f'{gid}\n')
            st = {'st_mode': (stat.S_IFREG | 0o444), 'st_size': size}
        elif path == '/pid':
            size = len(f'{pid}\n')
            st = {'st_mode': (stat.S_IFREG | 0o444), 'st_size': size}
        else:
            raise fuse.FuseOSError(errno.ENOENT)
        st['st_ctime'] = st['st_mtime'] = st['st_atime'] = time.time()
        return st

    @fuse.overrides(fuse.Operations)
    def open(self, path: str, flags: int) -> int:
        return 0

    @fuse.overrides(fuse.Operations)
    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        uid, gid, pid = fuse.fuse_get_context()

        def encoded(x):
            return (f'{x}\n').encode()

        if path == '/uid':
            return encoded(uid)[offset : offset + size]
        if path == '/gid':
            return encoded(gid)[offset : offset + size]
        if path == '/pid':
            return encoded(pid)[offset : offset + size]

        raise RuntimeError(f'unexpected path: {path!r}')

    @fuse.overrides(fuse.Operations)
    def readdir(self, path: str, fh: int) -> fuse.ReadDirResult:
        return ['.', '..', 'uid', 'gid', 'pid']


def cli(args=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('mount')
    args = parser.parse_args(args)

    logging.basicConfig(level=logging.DEBUG)
    fuse.FUSE(Context(), args.mount, foreground=True, ro=True)


if __name__ == '__main__':
    cli()

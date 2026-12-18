# Copyright (c) 2012 Terence Honles <terence@honles.com> (maintainer)
# Copyright (c) 2008 Giorgos Verigakis <verigak@gmail.com> (author)
# Copyright (c) 2024 Maximilian Knespel <mxmlnknp@gmail.com> (maintainer)
#
# Permission to use, copy, modify, and distribute this software for any
# purpose with or without fee is hereby granted, provided that the above
# copyright notice and this permission notice appear in all copies.
#
# THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
# WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
# MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
# ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
# WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
# ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
# OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

# Note that for ABI forward compatibility and other issues, most C-types should be initialized
# to 0 and the ctypes module does that for us out of the box!
# https://github.com/python/cpython/blob/f8a736b8e14ab839e1193cb1d3955b61c/Lib/test/test_ctypes/test_numbers.py#L95
# pylint: disable=redefined-outer-name

import contextlib
import ctypes
import enum
import errno
import functools
import inspect
import logging
import os
import platform
import struct
import sys
import warnings
from collections.abc import Iterable, Sequence
from ctypes import CFUNCTYPE, POINTER, c_char_p, c_int, c_size_t, c_ssize_t, c_uint, c_void_p
from ctypes.util import find_library
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from signal import SIG_DFL, SIGINT, SIGTERM, signal
from stat import S_IFDIR
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple, Optional, Union, cast, get_type_hints

FieldsEntry = Union[tuple[str, type], tuple[str, type, int]]
BitFieldsEntry = tuple[str, type, int]
ReadDirResult = Iterable[Union[str, tuple[str, dict[str, int], int], tuple[str, int, int]]]

if TYPE_CHECKING:
    c_byte_p = ctypes._Pointer[ctypes.c_byte]  # noqa: W212
    c_uint64_p = ctypes._Pointer[ctypes.c_uint64]  # noqa: W212
else:
    c_byte_p = ctypes.POINTER(ctypes.c_byte)
    c_uint64_p = ctypes.POINTER(ctypes.c_uint64)

log = logging.getLogger("fuse")


class FuseCapability(enum.Enum):
    '''
    A FUSE feature that a file system can request via 'fuse_conn_info.enable_capability' inside 'init_with_config'.

    This is a cross-platform enumeration over the capabilities of the supported FUSE implementations.
    '''

    # libfuse: https://github.com/libfuse/libfuse/blob/master/include/fuse_common.h
    # Enum values remove the 'FUSE_CAP_' prefix for readability.
    # (E) Enabled by default (in libfuse 3.18+) when supported by the kernel.
    # fmt: off
    # libfuse 2.9.9 capabilities
    ASYNC_READ           = enum.auto()  # (E)
    POSIX_LOCKS          = enum.auto()  # (E)
    ATOMIC_O_TRUNC       = enum.auto()  # (E)
    EXPORT_SUPPORT       = enum.auto()
    BIG_WRITES           = enum.auto()  # removed in libfuse 3
    DONT_MASK            = enum.auto()
    SPLICE_WRITE         = enum.auto()
    SPLICE_MOVE          = enum.auto()
    SPLICE_READ          = enum.auto()  # (E)
    FLOCK_LOCKS          = enum.auto()  # (E)
    IOCTL_DIR            = enum.auto()  # (E)
    # libfuse 3.0+ capabilities
    AUTO_INVAL_DATA      = enum.auto()  # (E)
    READDIRPLUS          = enum.auto()  # (E)  enabled by default when readdirplus exists
    READDIRPLUS_AUTO     = enum.auto()  # (E)  enabled by default when readdirplus and readdir exist
    ASYNC_DIO            = enum.auto()  # (E)
    WRITEBACK_CACHE      = enum.auto()
    NO_OPEN_SUPPORT      = enum.auto()
    PARALLEL_DIROPS      = enum.auto()
    POSIX_ACL            = enum.auto()
    HANDLE_KILLPRIV      = enum.auto()  # bit 20
    # Bit 21 (HANDLE_KILLPRIV_V2) and 22 have weirdly been used only much later than bit 24 (NO_OPENDIR_SUPPORT).
    HANDLE_KILLPRIV_V2   = enum.auto()  # libfuse 3.17+ bit 21
    # bit 22 has never been assigned a meaning (writing this as of libfuse 3.18).
    CACHE_SYMLINKS       = enum.auto()  # libfuse 3.10+ bit 23
    NO_OPENDIR_SUPPORT   = enum.auto()  # libfuse 3.5+  bit 24
    EXPLICIT_INVAL_DATA  = enum.auto()  # libfuse 3.9+
    EXPIRE_ONLY          = enum.auto()  # libfuse 3.13+
    SETXATTR_EXT         = enum.auto()  # libfuse 3.15+
    DIRECT_IO_ALLOW_MMAP = enum.auto()  # libfuse 3.17+
    PASSTHROUGH          = enum.auto()  # libfuse 3.17+
    NO_EXPORT_SUPPORT    = enum.auto()  # libfuse 3.17+
    OVER_IO_URING        = enum.auto()  # libfuse 3.18+
    ALLOW_IDMAP          = enum.auto()  # libfuse 3.19+
    SECURITY_CTX         = enum.auto()  # (E) libfuse 3.19+
    IO_URING_BUFPOOL     = enum.auto()  # libfuse 3.19+

    # macFUSE: https://github.com/macfuse/library/blob/master/include/fuse_common.h
    ACCESS_EXTENDED      = enum.auto()  # 23
    NODE_RWLOCK          = enum.auto()  # 24
    RENAME_SWAP          = enum.auto()  # 25
    RENAME_EXCL          = enum.auto()  # 26

    # WinFsp: https://github.com/winfsp/winfsp/blob/release/1.12/inc/fuse/fuse_common.h#L42-L58
    # READDIR_PLUS        = enum.auto()  # bit 21, file system supports enhanced readdir -> conflate with READDIRPLUS?
    READ_ONLY            = enum.auto()  # bit 22, file system is marked read-only
    STAT_EX              = enum.auto()  # bit 23, file system supports fuse_stat_ex
    DELETE_ACCESS        = enum.auto()  # bit 24, file system supports access with DELETE_OK

    # Shared by macFUSE and WinFsp, originally from OSXFUSE.
    ALLOCATE             = enum.auto()  # 27
    EXCHANGE_DATA        = enum.auto()  # 28
    CASE_INSENSITIVE     = enum.auto()  # 29
    VOL_RENAME           = enum.auto()  # 30
    XTIMES               = enum.auto()  # 31
    # fmt: on


def get_fuse_version(libfuse: ctypes.CDLL) -> tuple[int, int]:
    version = libfuse.fuse_version()
    if version < 100:
        return version // 10, version % 10
    if version < 1000:
        return version // 100, version % 100
    raise AttributeError(f"Version {version} of found library {libfuse._name} cannot be parsed!")


def _get_fuse_version_patch(libfuse: ctypes.CDLL) -> Optional[int]:
    'Parse the hotfix version from fuse_pkgversion(), which was added in libfuse 3.17.'
    package_version = getattr(libfuse, 'fuse_pkgversion', None)
    if package_version is None:
        return None
    package_version.restype = ctypes.c_char_p
    version = package_version()
    if not version:
        return None
    parts = version.split(b'.')
    if len(parts) < 3 or not all(part.isdigit() for part in parts[:3]):
        return None
    return int(parts[2])


# libfuse 3 releases through 3.18.3 are verified by tests/headers/download.sh and
# tests/test_struct_layout_headers.py. The hotfix is only compared for the newest known minor,
# because fuse_pkgversion() was added in libfuse 3.17 and older releases use a placeholder patch.
_MAX_KNOWN_LIBFUSE3_VERSION = (3, 18, 3)


def _is_known_libfuse3_version(fuse_version: tuple[int, int, int]) -> bool:
    return fuse_version[0] == 3 and fuse_version <= _MAX_KNOWN_LIBFUSE3_VERSION


@dataclass(frozen=True)
class _FuseContext:
    """Inputs that determine the ctypes layouts constructed by _FuseTypes."""

    system: str
    machine: str
    fuse_version: tuple[int, int, int]
    librefuse: bool = False
    has_feature_flags: bool = False
    libfuse: Optional[ctypes.CDLL] = dataclass_field(default=None, repr=False, compare=False)

    @classmethod
    def from_runtime(cls) -> '_FuseContext':
        "Detect the current platform, the FUSE library, and its API version."

        _system = platform.system()
        _machine = platform.machine()

        # Beware that FUSE_LIBRARY_PATH path was unchecked! If it is set to libfuse3.so.3.14.0,
        # then it will mount without error, but when trying to access the mount point, will give:
        #     Uncaught exception from FUSE operation setxattr, returning errno.EINVAL:
        #         'utf-8' codec can't decode byte 0xe8 in position 1: invalid continuation byte
        #     Traceback (most recent call last):
        #       File "fuse.py", line 820, in _wrapper
        #         return func(*args, **kwargs) or 0
        #                ^^^^^^^^^^^^^^^^^^^^^
        #       File "fuse.py", line 991, in setxattr
        #         name.decode(self.encoding),
        #         ^^^^^^^^^^^^^^^^^^^^^^^^^^
        #     UnicodeDecodeError: 'utf-8' codec can't decode byte 0xe8 in position 1:
        #     invalid continuation byte
        _libfuse_path = os.environ.get('FUSE_LIBRARY_PATH')
        _fallback_libfuse_path: Optional[str] = None
        if not _libfuse_path:
            if _system == 'Darwin':
                # libfuse dependency
                ctypes.CDLL(find_library('iconv'), ctypes.RTLD_GLOBAL)

                _libfuse_path = (
                    find_library('fuse4x') or find_library('osxfuse') or find_library('fuse') or find_library('fuse-t')
                )
            elif _system == 'NetBSD':
                # On NetBSD 10+ librefuse implements FUSE 3, targeting 3.10 compatibility.
                # On NetBSD, find_library only works if a C compiler or ld is in PATH (and e.g. not within pkgsrc
                # builds, where the compiler wrappers drop -lrefuse), so fall back to the soname of the base system
                # library. FUSE_LIBRARY_NAME overrides the base-system default, e.g., to select pkgsrc fuse3.
                _libfuse_name = os.environ.get('FUSE_LIBRARY_NAME')
                _libfuse_path = find_library(_libfuse_name or 'refuse')
                if not _libfuse_path and _libfuse_name is None:
                    _libfuse_path = 'librefuse.so.2'
            elif _system == 'Windows':
                # pytype: disable=module-attr
                try:
                    import _winreg as reg  # pytype: disable=import-error
                except ImportError:
                    import winreg as reg  # pytype: disable=import-error

                def reg32_get_value(rootkey, keyname, valname):
                    key, val = None, None
                    try:
                        key = reg.OpenKey(
                            rootkey, keyname, 0, reg.KEY_READ | reg.KEY_WOW64_32KEY
                        )  # pytype: disable=import-error
                        val = str(reg.QueryValueEx(key, valname)[0])
                    except OSError:  # pylint: disable=undefined-variable  # pytype: disable=name-error
                        pass
                    finally:
                        if key is not None:
                            reg.CloseKey(key)
                    return val

                _libfuse_path = reg32_get_value(reg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WinFsp", r"InstallDir")
                if _libfuse_path:
                    arch = "x64" if sys.maxsize > 0xFFFFFFFF else "x86"
                    _libfuse_path += f"bin\\winfsp-{arch}.dll"
                # pytype: enable=module-attr
            elif _system == 'SunOS':
                _libfuse_path = find_library(os.environ.get('FUSE_LIBRARY_NAME', 'fuse'))
                if not _libfuse_path:
                    # On Solaris/illumos, find_library only consults the default library path reported by
                    # crle -64 (/lib/64:/usr/lib/64). libfuse is not packaged by OmniOS, so also look where
                    # the SFE package and self-built installations put it. Only 64-bit directories are
                    # searched because a 64-bit Python cannot load 32-bit libraries.
                    for path in [
                        '/usr/gnu/lib/amd64/libfuse.so',
                        '/usr/local/lib/amd64/libfuse.so',
                        '/opt/local/lib/amd64/libfuse.so',
                        '/usr/lib/amd64/libfuse.so.2',
                        '/usr/lib/amd64/libfuse.so',
                        '/lib/amd64/libfuse.so.2',
                    ]:
                        if os.path.exists(path):
                            _libfuse_path = path
                            break
            elif _libfuse_name := os.environ.get('FUSE_LIBRARY_NAME'):
                _libfuse_path = find_library(_libfuse_name)
            elif _system == 'Linux':
                _libfuse_path = find_library('fuse3')
                _fallback_libfuse_path = find_library('fuse')
                if not _libfuse_path:
                    _libfuse_path = _fallback_libfuse_path
                    _fallback_libfuse_path = None
            else:
                _libfuse_path = find_library('fuse')
                if not _libfuse_path:
                    _libfuse_path = find_library('fuse3')

        if not _libfuse_path:
            raise OSError('Unable to find libfuse')

        _libfuse_paths = [_libfuse_path]
        if _fallback_libfuse_path:
            _libfuse_paths.append(_fallback_libfuse_path)
        for index, _libfuse_path in enumerate(_libfuse_paths):
            _libfuse = ctypes.CDLL(_libfuse_path)

            # NetBSD's librefuse is a FUSE reimplementation on top of puffs (no perfused daemon needed).
            # Its struct layouts differ from libfuse and are fixed, i.e. independent of the FUSE API version.
            # fuse_pkgversion() returns e.g. "ReFUSE 3.10" for librefuse, but e.g. "3.18.2" for libfuse 3
            # (pkgsrc fuse3).
            _librefuse = False
            if _system == 'NetBSD' and hasattr(_libfuse, 'fuse_pkgversion'):
                _libfuse.fuse_pkgversion.restype = ctypes.c_char_p
                _librefuse = (_libfuse.fuse_pkgversion() or b'').startswith(b'ReFUSE')

            fuse_version_major, fuse_version_minor = get_fuse_version(_libfuse)
            version_patch = _get_fuse_version_patch(_libfuse)
            # Assume the most recent patch version in case it cannot be determined from the version string.
            fuse_version = (fuse_version_major, fuse_version_minor, 9 if version_patch is None else version_patch)
            if (
                index + 1 < len(_libfuse_paths)
                and fuse_version_major == 3
                and not _is_known_libfuse3_version(fuse_version)
            ):
                log.warning(
                    "Ignoring libfuse %s at %s because its ABI was not verified. Falling back to %s.",
                    '.'.join(map(str, fuse_version)),
                    _libfuse_path,
                    _libfuse_paths[index + 1],
                )
                continue
            break

        if fuse_version_major == 2 and fuse_version_minor < 6:
            raise AttributeError(
                f"Found library {_libfuse_path} is too old: {fuse_version_major}.{fuse_version_minor}. "
                "There have been several ABI breaks in each version. Libfuse < 2.6 is not supported!"
            )
        if fuse_version_major != 2 and not (fuse_version_major == 3 and _system in ('Linux', 'NetBSD')):
            raise AttributeError(
                f"Found library {_libfuse_path} has wrong major version: {fuse_version_major}. "
                "Expected FUSE 2, or FUSE 3 on Linux and NetBSD!"
            )

        has_feature_flags = (
            fuse_version >= (3, 17, 1)
            and not _librefuse
            and hasattr(_libfuse, 'fuse_set_feature_flag')
            and hasattr(_libfuse, 'fuse_get_feature_flag')
            and hasattr(_libfuse, 'fuse_unset_feature_flag')
        )
        return cls(
            system=_system,
            machine=_machine,
            fuse_version=fuse_version,
            librefuse=_librefuse,
            has_feature_flags=has_feature_flags,
            libfuse=_libfuse,
        )


# Check FUSE major version changes by cloning https://github.com/libfuse/libfuse.git
# and check the diff with:
#     git diff -w fuse-2.9.9 fuse-3.0.0 include/fuse.h
# or with comments stripped and diffed:
#    colordiff <( gcc -fpreprocessed -dD -E -P -Wno-all -x c \
#                     <( git show fuse-2.9.9:include/fuse.h ) ) \
#              <( gcc -fpreprocessed -dD -E -P -Wno-all -x c \
#                 <( git show fuse-3.0.2:include/fuse.h ) )
# and repeat for fuse_common.h and possibly over included headers, or check
# the official changelog:
# https://github.com/libfuse/libfuse/blob/master/ChangeLog.rst#libfuse-300-2016-12-08
#
# Header changes summarized:
#  - Added enum fuse_readdir_flags, which is added as last argument to readdir.
#  - Added enum fuse_fill_dir_flags, which is added to the fuse_fill_dir_t
#    function callback argument to readdir.
#  - Removed fuse_operations.getdir and related types fuse_dirh_t.
#    Was already deprecated in favor of readdir.
#  - Added fuse_fill_dir_flags to fuse_dirfil_t callback function pointer that
#    is used for readdir.
#  - Added fuse_config struct, which is the new second parameter of
#    fuse_operations.init.
#  - Added new fuse_file_info struct (fuse_common.h), which is added as
#    additional arguments to:
#    - Added as last argument to: getattr, chmod, chown, truncate, utimens.
#    - This argument already existed for: open, read, write, flush, release, fsync,
#      opendir, readdir, releasedir, fsyncdir, create, ftruncate, fgetattr, lock,
#      ioctl, read_buf, fallocate, poll, write_buf, flock.
#  - Added unsigned int flags to rename.
#  - Removed utime in favor of utimens, which has been added in libFUSE 2.6.
#  - Removed deprecated functions: fuse_fs_fgetattr, fuse_fs_ftruncate,
#    fuse_invalidate, and fuse_is_lib_option.
#  - Removed flags from fuse_operations: flag_nullpath_ok, flag_nopath,
#    flag_utime_omit_ok, flag_reserved. These are now in the new fuse_config struct.
#  - Added version argument to fuse_main_real, but this should not be called directly
#    anyway and instead the fuse_main wrapper, which is unchanged should be called.
#  - Removed first argument struct fuse_chan* from fuse_new.
#  - Removed fuse_chan* return value from fuse_mount and fuse_chan* argument from
#    fuse_unmount (and moved both methods from fuse_common.h into fuse.h).
#  - Added int clone_fd argument to fuse_loop_mt.
#  - Added macro definitions for constants FUSE_CAP_* to fuse_common.h.
#  - Added fuse_apply_conn_info_opts to fuse_common.h, see the official changelog
#    for reasoning.


class _FuseTypes:
    """Construct the ctypes types for the FUSE implementation described by a _FuseContext."""

    def __init__(self, context: _FuseContext) -> None:
        self.context = context
        _system = context.system
        _machine = context.machine
        fuse_version_major, fuse_version_minor, _fuse_version_hotfix = context.fuse_version
        fuse_version = context.fuse_version
        _librefuse = context.librefuse

        if _system == 'Windows' or _system.startswith('CYGWIN'):
            # NOTE:
            #
            # sizeof(long)==4 on Windows 32-bit and 64-bit
            # sizeof(long)==4 on Cygwin 32-bit and ==8 on Cygwin 64-bit
            #
            # We have to fix up c_long and c_ulong so that it matches the
            # Cygwin (and UNIX) sizes when run on Windows.
            c_win_long = ctypes.c_int64 if sys.maxsize > 0xFFFFFFFF else ctypes.c_int32
            c_win_ulong = ctypes.c_uint64 if sys.maxsize > 0xFFFFFFFF else ctypes.c_uint32

        class c_timespec(ctypes.Structure):
            if _system == 'Windows' or _system.startswith('CYGWIN'):
                _fields_ = [('tv_sec', c_win_long), ('tv_nsec', c_win_long)]
            elif _system in ('OpenBSD', 'FreeBSD', 'NetBSD'):
                # https://github.com/NetBSD/src/blob/netbsd-10/sys/sys/timespec.h#L47
                # https://github.com/NetBSD/src/blob/netbsd-10/sys/arch/hpc/stand/include/machine/types.h#L40
                _fields_ = [('tv_sec', ctypes.c_int64), ('tv_nsec', ctypes.c_long)]
            else:
                _fields_ = [('tv_sec', ctypes.c_long), ('tv_nsec', ctypes.c_long)]

        c_time_t: type
        if _system in ('OpenBSD', 'FreeBSD', 'NetBSD', 'Windows') or _system.startswith('CYGWIN'):
            c_time_t = ctypes.c_int64
        else:
            c_time_t = ctypes.c_long

        class c_utimbuf(ctypes.Structure):
            # https://man7.org/linux/man-pages/man2/utimes.2.html#DESCRIPTION
            _fields_ = [('actime', c_time_t), ('modtime', c_time_t)]

        # Set non-FUSE-specific kernel type definitions.
        if _system in ('Darwin', 'FreeBSD'):
            enotsup = 45

            c_dev_t: type = ctypes.c_uint64 if _system == 'FreeBSD' else ctypes.c_int32
            c_fsblkcnt_t: type = ctypes.c_ulong
            c_fsfilcnt_t: type = ctypes.c_ulong
            c_gid_t: type = ctypes.c_uint32
            c_mode_t: type = ctypes.c_uint16
            c_off_t: type = ctypes.c_int64
            c_pid_t: type = ctypes.c_int32
            c_uid_t: type = ctypes.c_uint32
            if _system == 'Darwin':
                # macFUSE's fuse.h adds a uint32_t position argument to setxattr and getxattr (#ifdef __APPLE__),
                # see Operations.getxattr.
                setxattr_t = ctypes.CFUNCTYPE(
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    c_byte_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                    ctypes.c_uint32,
                )
                getxattr_t = ctypes.CFUNCTYPE(
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    c_byte_p,
                    ctypes.c_size_t,
                    ctypes.c_uint32,
                )
                c_fsblkcnt_t: type = ctypes.c_uint  # type: ignore[no-redef]
                c_fsfilcnt_t: type = ctypes.c_uint  # type: ignore[no-redef]
                # https://github.com/apple-oss-distributions/xnu/blob/xnu-11215.1.10/bsd/sys/stat.h
                _c_stat__fields_: Sequence[FieldsEntry] = [
                    ('st_dev', c_dev_t),
                    ('st_mode', c_mode_t),
                    ('st_nlink', ctypes.c_uint16),
                    ('st_ino', ctypes.c_uint64),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('st_rdev', c_dev_t),
                    ('st_atimespec', c_timespec),
                    ('st_mtimespec', c_timespec),
                    ('st_ctimespec', c_timespec),
                    ('st_birthtimespec', c_timespec),
                    ('st_size', c_off_t),
                    ('st_blocks', ctypes.c_int64),
                    ('st_blksize', ctypes.c_int32),
                    ('st_flags', ctypes.c_uint32),
                    ('st_gen', ctypes.c_uint32),
                    ('st_lspare', ctypes.c_int32),
                    ('st_qspare', ctypes.c_int64 * 2),
                ]
            else:
                # FreeBSD uses vanilla libfuse: unlike macFUSE, there is no position argument.
                setxattr_t = ctypes.CFUNCTYPE(
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    c_byte_p,
                    ctypes.c_size_t,
                    ctypes.c_int,
                )
                getxattr_t = ctypes.CFUNCTYPE(
                    ctypes.c_int,
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                    c_byte_p,
                    ctypes.c_size_t,
                )
                # FreeBSD amd64 struct stat layout
                # https://github.com/freebsd/freebsd-src/blob/releng/14.3/sys/sys/stat.h#L159
                # Use explicit 64-bit integers for dev and ino to avoid changing global typedefs.
                _c_stat__fields_ = [
                    ('st_dev', ctypes.c_uint64),
                    ('st_ino', ctypes.c_uint64),
                    ('st_nlink', ctypes.c_uint64),
                    ('st_mode', c_mode_t),
                    ('st_bsdflags', ctypes.c_int16),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('st_padding1', ctypes.c_int32),
                    ('st_rdev', ctypes.c_uint64),
                    ('st_atimespec', c_timespec),
                    ('st_mtimespec', c_timespec),
                    ('st_ctimespec', c_timespec),
                    ('st_birthtimespec', c_timespec),
                    ('st_size', c_off_t),
                    ('st_blocks', ctypes.c_int64),
                    ('st_blksize', ctypes.c_int32),
                    ('st_flags', ctypes.c_uint32),
                    ('st_gen', ctypes.c_uint64),
                    ('st_filerev', ctypes.c_uint64),
                    ('st_spare', ctypes.c_int64 * 9),
                ]
        elif _system == 'Linux':
            enotsup = 95

            # sys/statvfs.h
            c_fsblkcnt_t = ctypes.c_ulonglong
            c_fsfilcnt_t = ctypes.c_ulonglong

            # https://man7.org/linux/man-pages/man0/sys_types.h.0p.html
            c_dev_t = ctypes.c_ulonglong
            c_gid_t = ctypes.c_uint
            c_mode_t = ctypes.c_uint
            c_off_t = ctypes.c_longlong
            c_pid_t = ctypes.c_int
            c_uid_t = ctypes.c_uint

            # sys/xattr.h
            setxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, c_byte_p, ctypes.c_size_t, ctypes.c_int
            )
            getxattr_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, c_byte_p, ctypes.c_size_t)

            # https://github.com/torvalds/linux/blob/v6.18/arch/x86/include/uapi/asm/stat.h#L83-L104
            # -> See /arch/<arch> subfolders. Unfortunately, arch=arm64 does not have stat.h for some reason.
            if _machine == 'x86_64':
                _c_stat__fields_ = [
                    ('st_dev', c_dev_t),
                    ('st_ino', ctypes.c_ulong),
                    ('st_nlink', ctypes.c_ulong),
                    ('st_mode', c_mode_t),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('__pad0', ctypes.c_int),
                    ('st_rdev', c_dev_t),
                    ('st_size', c_off_t),
                    ('st_blksize', ctypes.c_long),
                    ('st_blocks', ctypes.c_long),
                    ('st_atimespec', c_timespec),
                    ('st_mtimespec', c_timespec),
                    ('st_ctimespec', c_timespec),
                    ('reserved', ctypes.c_long * 3),
                ]
            elif _machine == 'mips':
                _c_stat__fields_ = [
                    ('st_dev', c_dev_t),
                    ('__pad1_1', ctypes.c_ulong),
                    ('__pad1_2', ctypes.c_ulong),
                    ('__pad1_3', ctypes.c_ulong),
                    ('st_ino', ctypes.c_ulong),
                    ('st_mode', c_mode_t),
                    ('st_nlink', ctypes.c_ulong),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('st_rdev', c_dev_t),
                    ('__pad2_1', ctypes.c_ulong),
                    ('__pad2_2', ctypes.c_ulong),
                    ('st_size', c_off_t),
                    ('__pad3', ctypes.c_ulong),
                    ('st_atimespec', c_timespec),
                    ('__pad4', ctypes.c_ulong),
                    ('st_mtimespec', c_timespec),
                    ('__pad5', ctypes.c_ulong),
                    ('st_ctimespec', c_timespec),
                    ('__pad6', ctypes.c_ulong),
                    ('st_blksize', ctypes.c_long),
                    ('st_blocks', ctypes.c_long),
                    ('__pad7_1', ctypes.c_ulong),
                    ('__pad7_2', ctypes.c_ulong),
                    ('__pad7_3', ctypes.c_ulong),
                    ('__pad7_4', ctypes.c_ulong),
                    ('__pad7_5', ctypes.c_ulong),
                    ('__pad7_6', ctypes.c_ulong),
                    ('__pad7_7', ctypes.c_ulong),
                    ('__pad7_8', ctypes.c_ulong),
                    ('__pad7_9', ctypes.c_ulong),
                    ('__pad7_10', ctypes.c_ulong),
                    ('__pad7_11', ctypes.c_ulong),
                    ('__pad7_12', ctypes.c_ulong),
                    ('__pad7_13', ctypes.c_ulong),
                    ('__pad7_14', ctypes.c_ulong),
                ]
            elif _machine == 'ppc':
                _c_stat__fields_ = [
                    ('st_dev', c_dev_t),
                    ('st_ino', ctypes.c_ulonglong),
                    ('st_mode', c_mode_t),
                    ('st_nlink', ctypes.c_uint),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('st_rdev', c_dev_t),
                    ('__pad2', ctypes.c_ushort),
                    ('st_size', c_off_t),
                    ('st_blksize', ctypes.c_long),
                    ('st_blocks', ctypes.c_longlong),
                    ('st_atimespec', c_timespec),
                    ('st_mtimespec', c_timespec),
                    ('st_ctimespec', c_timespec),
                    ('__glibc_reserved4', ctypes.c_ulong),
                    ('__glibc_reserved5', ctypes.c_ulong),
                ]
            elif _machine in ('ppc64', 'ppc64le'):
                _c_stat__fields_ = [
                    ('st_dev', c_dev_t),
                    ('st_ino', ctypes.c_ulong),
                    ('st_nlink', ctypes.c_ulong),
                    ('st_mode', c_mode_t),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('__pad', ctypes.c_uint),
                    ('st_rdev', c_dev_t),
                    ('st_size', c_off_t),
                    ('st_blksize', ctypes.c_long),
                    ('st_blocks', ctypes.c_long),
                    ('st_atimespec', c_timespec),
                    ('st_mtimespec', c_timespec),
                    ('st_ctimespec', c_timespec),
                    ('__glibc_reserved4', ctypes.c_ulong),
                    ('__glibc_reserved5', ctypes.c_ulong),
                    ('__glibc_reserved6', ctypes.c_ulong),
                ]
            elif _machine in ('aarch64', 'riscv64'):
                _c_stat__fields_ = [
                    ('st_dev', c_dev_t),
                    ('st_ino', ctypes.c_ulong),
                    ('st_mode', c_mode_t),
                    ('st_nlink', ctypes.c_uint),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('st_rdev', c_dev_t),
                    ('__pad1', ctypes.c_ulong),
                    ('st_size', c_off_t),
                    ('st_blksize', ctypes.c_int),
                    ('__pad2', ctypes.c_int),
                    ('st_blocks', ctypes.c_long),
                    ('st_atimespec', c_timespec),
                    ('st_mtimespec', c_timespec),
                    ('st_ctimespec', c_timespec),
                    ('__reserved', ctypes.c_ulong),  # unclear what this is
                ]
            elif _machine in ('i386', 'i686'):
                _c_stat__fields_ = [
                    ('st_dev', c_dev_t),
                    ('__pad1', ctypes.c_ushort),
                    ('__st_ino', ctypes.c_ulong),
                    ('st_mode', c_mode_t),
                    ('st_nlink', ctypes.c_uint),
                    ('st_uid', c_uid_t),
                    ('st_gid', c_gid_t),
                    ('st_rdev', c_dev_t),
                    ('__pad2', ctypes.c_ushort),
                    ('st_size', c_off_t),
                    ('st_blksize', ctypes.c_long),
                    ('st_blocks', ctypes.c_longlong),
                    ('st_atimespec', c_timespec),
                    ('st_mtimespec', c_timespec),
                    ('st_ctimespec', c_timespec),
                    ('st_ino', ctypes.c_ulonglong),
                ]
            else:
                raise NotImplementedError(
                    f"Unsupported Linux machine {_machine!r}. Please add a struct stat layout for it."
                )
        elif _system == 'Windows' or _system.startswith('CYGWIN'):
            enotsup = 129 if _system == 'Windows' else 134
            c_dev_t = ctypes.c_uint
            c_fsblkcnt_t = c_win_ulong
            c_fsfilcnt_t = c_win_ulong
            c_gid_t = ctypes.c_uint
            c_mode_t = ctypes.c_uint
            c_off_t = ctypes.c_longlong
            c_pid_t = ctypes.c_int
            c_uid_t = ctypes.c_uint
            setxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_char_p,
                c_byte_p,
                ctypes.c_size_t,
                ctypes.c_int,
            )
            getxattr_t = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, c_byte_p, ctypes.c_size_t)
            _c_stat__fields_ = [
                ('st_dev', c_dev_t),
                ('st_ino', ctypes.c_ulonglong),
                ('st_mode', c_mode_t),
                ('st_nlink', ctypes.c_ushort),
                ('st_uid', c_uid_t),
                ('st_gid', c_gid_t),
                ('st_rdev', c_dev_t),
                ('st_size', c_off_t),
                ('st_atimespec', c_timespec),
                ('st_mtimespec', c_timespec),
                ('st_ctimespec', c_timespec),
                ('st_blksize', ctypes.c_int),
                ('st_blocks', ctypes.c_longlong),
                ('st_birthtimespec', c_timespec),
            ]
        elif _system == 'OpenBSD':
            enotsup = 91
            c_dev_t = ctypes.c_int32
            c_uid_t = ctypes.c_uint32
            c_gid_t = ctypes.c_uint32
            c_mode_t = ctypes.c_uint32
            c_off_t = ctypes.c_int64
            c_pid_t = ctypes.c_int32
            c_ino_t = ctypes.c_uint64
            c_nlink_t = ctypes.c_uint32
            c_blkcnt_t = ctypes.c_int64
            c_blksize_t = ctypes.c_int32
            setxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_char_p,
                c_byte_p,
                ctypes.c_size_t,
                ctypes.c_int,
            )
            getxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_char_p,
                c_byte_p,
                ctypes.c_size_t,
            )
            c_fsblkcnt_t = ctypes.c_uint64
            c_fsfilcnt_t = ctypes.c_uint64
            _c_stat__fields_ = [
                ('st_mode', c_mode_t),
                ('st_dev', c_dev_t),
                ('st_ino', c_ino_t),
                ('st_nlink', c_nlink_t),
                ('st_uid', c_uid_t),
                ('st_gid', c_gid_t),
                ('st_rdev', c_dev_t),
                ('st_atimespec', c_timespec),
                ('st_mtimespec', c_timespec),
                ('st_ctimespec', c_timespec),
                ('st_size', c_off_t),
                ('st_blocks', c_blkcnt_t),
                ('st_blksize', c_blksize_t),
                ('st_flags', ctypes.c_uint32),
                ('st_gen', ctypes.c_uint32),
                ('st_birthtimespec', c_timespec),
            ]
        elif _system == 'NetBSD':
            enotsup = 45
            c_dev_t = ctypes.c_uint64
            c_uid_t = ctypes.c_uint32
            c_gid_t = ctypes.c_uint32
            c_mode_t = ctypes.c_uint32
            c_off_t = ctypes.c_int64
            c_pid_t = ctypes.c_int32
            setxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_byte),
                ctypes.c_size_t,
                ctypes.c_int,
            )
            getxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_char_p,
                ctypes.POINTER(ctypes.c_byte),
                ctypes.c_size_t,
            )
            c_fsblkcnt_t = ctypes.c_uint64
            c_fsfilcnt_t = ctypes.c_uint64
            # https://github.com/NetBSD/src/blob/2a172fadee81450ba400e49c8ed98857bedec65c/sys/sys/stat.h#L59-L89
            _c_stat__fields_ = [
                ('st_dev', c_dev_t),
                ('st_mode', c_mode_t),
                ('_padding0', ctypes.c_uint32),  # alignment padding implied by the next member
                ('st_ino', ctypes.c_uint64),
                ('st_nlink', ctypes.c_uint32),
                ('st_uid', c_uid_t),
                ('st_gid', c_gid_t),
                ('_padding1', ctypes.c_uint32),  # alignment padding implied by the next member
                ('st_rdev', c_dev_t),
                ('st_atimespec', c_timespec),
                ('st_mtimespec', c_timespec),
                ('st_ctimespec', c_timespec),
                ('st_birthtimespec', c_timespec),
                ('st_size', c_off_t),
                ('st_blocks', ctypes.c_int64),
                ('st_blksize', ctypes.c_int32),
                ('st_flags', ctypes.c_uint32),
                ('st_gen', ctypes.c_uint32),
                ('st_spare', ctypes.c_uint32 * 2),
            ]
        elif _system == 'SunOS':
            enotsup = 48
            c_dev_t = ctypes.c_uint64
            c_uid_t = ctypes.c_uint32
            c_gid_t = ctypes.c_uint32
            c_mode_t = ctypes.c_uint32
            c_off_t = ctypes.c_int64
            c_pid_t = ctypes.c_int32
            setxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_char_p,
                c_byte_p,
                ctypes.c_size_t,
                ctypes.c_int,
            )
            getxattr_t = ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_char_p,
                c_byte_p,
                ctypes.c_size_t,
            )
            c_fsblkcnt_t = ctypes.c_uint64
            c_fsfilcnt_t = ctypes.c_uint64
            _c_stat__fields_ = [
                ('st_dev', c_dev_t),
                ('st_ino', ctypes.c_uint64),
                ('st_mode', c_mode_t),
                ('st_nlink', ctypes.c_uint32),
                ('st_uid', c_uid_t),
                ('st_gid', c_gid_t),
                ('st_rdev', c_dev_t),
                ('st_size', c_off_t),
                ('st_atimespec', c_timespec),
                ('st_mtimespec', c_timespec),
                ('st_ctimespec', c_timespec),
                ('st_blksize', ctypes.c_int32),
                ('st_blocks', ctypes.c_int64),
                ('st_fstype', ctypes.c_char * 16),
            ]
        else:
            raise NotImplementedError(_system + ' is not supported.')

        class c_stat(ctypes.Structure):
            _fields_ = _c_stat__fields_

        # https://pubs.opengroup.org/onlinepubs/9699919799/basedefs/sys_statvfs.h.html
        if _system == 'FreeBSD':
            c_fsblkcnt_t = ctypes.c_uint64
            c_fsfilcnt_t = ctypes.c_uint64

        class c_statvfs(ctypes.Structure):
            if _system == 'FreeBSD':
                # https://github.com/freebsd/freebsd-src/blob/b1c3a4d75f4ff74218434a11cdd4e/sys/sys/statvfs.h#L57-L68
                _fields_ = [
                    ('f_bavail', c_fsblkcnt_t),
                    ('f_bfree', c_fsblkcnt_t),
                    ('f_blocks', c_fsblkcnt_t),
                    ('f_favail', c_fsfilcnt_t),
                    ('f_ffree', c_fsfilcnt_t),
                    ('f_files', c_fsfilcnt_t),
                    ('f_bsize', ctypes.c_ulong),
                    ('f_flag', ctypes.c_ulong),
                    ('f_frsize', ctypes.c_ulong),
                    ('f_fsid', ctypes.c_ulong),
                    ('f_namemax', ctypes.c_ulong),
                ]
            elif _system == 'Windows' or _system.startswith('CYGWIN'):
                _fields_ = [
                    ('f_bsize', c_win_ulong),
                    ('f_frsize', c_win_ulong),
                    ('f_blocks', c_fsblkcnt_t),
                    ('f_bfree', c_fsblkcnt_t),
                    ('f_bavail', c_fsblkcnt_t),
                    ('f_files', c_fsfilcnt_t),
                    ('f_ffree', c_fsfilcnt_t),
                    ('f_favail', c_fsfilcnt_t),
                    ('f_fsid', c_win_ulong),
                    ('f_flag', c_win_ulong),
                    ('f_namemax', c_win_ulong),
                ]
            elif _system == 'NetBSD':
                # https://github.com/NetBSD/src/blob/2a172fadee81450ba400e49c8ed98857bedec65c/sys/sys/statvfs.h#L66-L100
                _fields_ = [
                    ('f_flag', ctypes.c_ulong),
                    ('f_bsize', ctypes.c_ulong),
                    ('f_frsize', ctypes.c_ulong),
                    ('f_iosize', ctypes.c_ulong),
                    ('f_blocks', c_fsblkcnt_t),
                    ('f_bfree', c_fsblkcnt_t),
                    ('f_bavail', c_fsblkcnt_t),
                    ('f_bresvd', c_fsblkcnt_t),
                    ('f_files', c_fsfilcnt_t),
                    ('f_ffree', c_fsfilcnt_t),
                    ('f_favail', c_fsfilcnt_t),
                    ('f_fresvd', c_fsfilcnt_t),
                    ('f_syncreads', ctypes.c_uint64),
                    ('f_syncwrites', ctypes.c_uint64),
                    ('f_asyncreads', ctypes.c_uint64),
                    ('f_asyncwrites', ctypes.c_uint64),
                    ('f_fsidx', ctypes.c_int32 * 2),  # NetBSD compatible fsid
                    ('f_fsid', ctypes.c_ulong),  # POSIX compatible fsid
                    ('f_namemax', ctypes.c_ulong),
                    ('f_owner', c_uid_t),
                    ('f_spare', ctypes.c_uint64 * 4),
                    ('f_fstypename', ctypes.c_char * 32),
                    ('f_mntonname', ctypes.c_char * 1024),
                    ('f_mntfromname', ctypes.c_char * 1024),
                    ('f_mntfromlabel', ctypes.c_char * 1024),
                ]
            elif _system == 'SunOS':
                # Source: /usr/include/sys/statvfs.h
                _fields_ = [
                    ('f_bsize', ctypes.c_ulong),
                    ('f_frsize', ctypes.c_ulong),
                    ('f_blocks', c_fsblkcnt_t),
                    ('f_bfree', c_fsblkcnt_t),
                    ('f_bavail', c_fsblkcnt_t),
                    ('f_files', c_fsfilcnt_t),
                    ('f_ffree', c_fsfilcnt_t),
                    ('f_favail', c_fsfilcnt_t),
                    ('f_fsid', ctypes.c_ulong),
                    ('f_basetype', ctypes.c_char * 16),
                    ('f_flag', ctypes.c_ulong),
                    ('f_namemax', ctypes.c_ulong),
                    ('f_fstr', ctypes.c_char * 32),
                ]
            else:
                # https://sourceware.org/git?p=glibc.git;a=blob;f=bits/
                #   statvfs.h;h=ea89d9004d834c81874de00b5e3f5617d3096ccc;hb=HEAD#l33
                _fields_ = [
                    ('f_bsize', ctypes.c_ulong),
                    ('f_frsize', ctypes.c_ulong),
                    ('f_blocks', c_fsblkcnt_t),
                    ('f_bfree', c_fsblkcnt_t),
                    ('f_bavail', c_fsblkcnt_t),
                    ('f_files', c_fsfilcnt_t),
                    ('f_ffree', c_fsfilcnt_t),
                    ('f_favail', c_fsfilcnt_t),
                    ('f_fsid', ctypes.c_ulong),
                ]
                # glibc and little-endian musl insert an int pad before f_flag on 32-bit Linux.
                # Big-endian musl and Bionic use different layouts and are not modeled.
                if _system == 'Linux' and ctypes.sizeof(ctypes.c_void_p) == 4:
                    _fields_ += [('__f_unused', ctypes.c_int)]
                _fields_ += [
                    ('f_flag', ctypes.c_ulong),
                    ('f_namemax', ctypes.c_ulong),
                ]
                if _system == 'Linux':  # Linux x86_64 and aarch64
                    _fields_ += [
                        ('f_type', ctypes.c_uint),
                        ('__f_spare', ctypes.c_uint * 5),
                    ]

        if (
            _system == 'Linux' and not (_machine.startswith('mips') and ctypes.sizeof(ctypes.c_void_p) == 4)
        ) or _system.startswith('CYGWIN'):
            # https://github.com/torvalds/linux/blob/20371ba120635d9ab7fc767049710/include/uapi/asm-generic/fcntl.h#L195
            # Cygwin's struct flock uses the generic Linux/BSD layout.
            class c_flock_t(ctypes.Structure):  # type: ignore
                _fields_ = [
                    ('l_type', ctypes.c_short),
                    ('l_whence', ctypes.c_short),
                    ('l_start', c_off_t),
                    ('l_len', c_off_t),
                    ('l_pid', c_pid_t),
                ]

        elif _system == 'Linux':
            # 32-bit MIPS has l_sysid and a four-long pad, see __ARCH_FLOCK_EXTRA_SYSID and __ARCH_FLOCK_PAD in
            # https://github.com/torvalds/linux/blob/20371ba120635d9ab7fc76704971/arch/mips/include/uapi/asm/fcntl.h#L53
            class c_flock_t(ctypes.Structure):  # type: ignore
                _fields_ = [
                    ('l_type', ctypes.c_short),
                    ('l_whence', ctypes.c_short),
                    ('l_start', c_off_t),
                    ('l_len', c_off_t),
                    ('l_sysid', ctypes.c_long),
                    ('l_pid', c_pid_t),
                    ('l_pad', ctypes.c_long * 4),
                ]

        elif _system == 'FreeBSD':
            # https://github.com/freebsd/freebsd-src/blob/releng/14.3/sys/sys/fcntl.h#L305
            class c_flock_t(ctypes.Structure):  # type: ignore
                _fields_ = [
                    ('l_start', c_off_t),
                    ('l_len', c_off_t),
                    ('l_pid', c_pid_t),
                    ('l_type', ctypes.c_short),
                    ('l_whence', ctypes.c_short),
                    ('l_sysid', ctypes.c_int),  # Additional over OpenBSD-variants
                ]

        elif _system in ('NetBSD', 'OpenBSD', 'Darwin'):
            # https://github.com/NetBSD/src/blob/netbsd-10/sys/sys/fcntl.h#L262
            # https://github.com/openbsd/src/blob/a465f6177bcfdb2ffa9f98c7ca0780392688fc0d/sys/sys/fcntl.h#L180
            # https://github.com/apple-oss-distributions/xnu/blob/xnu-11215.1.10/bsd/sys/fcntl.h#L504
            class c_flock_t(ctypes.Structure):  # type: ignore
                _fields_ = [
                    ('l_start', c_off_t),
                    ('l_len', c_off_t),
                    ('l_pid', c_pid_t),
                    ('l_type', ctypes.c_short),
                    ('l_whence', ctypes.c_short),
                ]

        elif _system == 'SunOS':
            # https://github.com/illumos/illumos-gate/blob/master/usr/src/uts/common/sys/fcntl.h#L247
            class c_flock_t(ctypes.Structure):  # type: ignore
                _fields_ = [
                    ('l_type', ctypes.c_short),
                    ('l_whence', ctypes.c_short),
                    ('l_start', c_off_t),
                    ('l_len', c_off_t),
                    ('l_sysid', ctypes.c_int),
                    ('l_pid', c_pid_t),
                    ('l_pad', ctypes.c_long * 4),
                ]

        elif _system == 'Windows':
            # WinFsp uses struct fuse_flock with this layout instead of the system struct flock, see
            # https://github.com/winfsp/winfsp/blob/master/inc/fuse/winfsp_fuse.h#L195
            class c_flock_t(ctypes.Structure):  # type: ignore
                _fields_ = [
                    ('l_type', ctypes.c_int16),
                    ('l_whence', ctypes.c_int16),
                    ('l_start', c_off_t),
                    ('l_len', c_off_t),
                    ('l_pid', c_pid_t),
                ]

        else:
            raise NotImplementedError(f"struct flock layout for {_system} is not known!")

        # fuse_file_info as defined in fuse_common.h. Changes in FUSE 3:
        #  - fh_old was removed
        #  - poll_events was added
        #  - writepage was added to the bitfield, but the padding was not decreased,
        #    so now there are 33 bits in total, which probably lead to some unwanted
        #    padding in libfuse 3.0.2. This has been made explicit since libfuse 3.7.0:
        #    https://github.com/libfuse/libfuse/commit/1d8e8ca94a3faa635afd1a3bd8d7d26472063a3f
        #  - 3.0.0 -> 3.4.2: no change (flags and padding did add up to 33 bits from the beginning)
        #  - 3.4.2 -> 3.5.0: cache_readdir added correctly
        #  - 3.5.0 -> 3.6.2: no change
        #  - 3.6.2 -> 3.7.0: padding 2 was explicitly added but did exist because of alignment
        #  - 3.7.0 -> 3.10.5: no change
        #  - 3.10.5 -> 3.11.0: noflush added correctly
        #  - 3.11.0 -> 3.13.1: no change
        #  - 3.13.1 -> 3.14.1: parallel_direct_writes was added in the middle.
        #                      Padding was correctly decreased by 1.
        #  - 3.14.1 -> 3.16.2: no change
        #  - 3.16.2 -> 3.17.1: padding3 was made explicit, backing_id, compat_flags and reserved[2] were added
        #                      at the end, which increases the size from 40 B to 64 B.
        #  - 3.17.1 -> 3.18.0: statx was added to fuse_operations
        #  - 3.18.3: kill_suidgid was added to the bitfield
        _fuse_int32 = ctypes.c_int32 if (fuse_version_major, fuse_version_minor) >= (3, 17) else ctypes.c_int
        _fuse_uint32 = ctypes.c_uint32 if (fuse_version_major, fuse_version_minor) >= (3, 17) else ctypes.c_uint
        _fuse_file_info_fields_: list[FieldsEntry] = []
        _fuse_file_info_fields_bitfield: list[BitFieldsEntry] = []
        if _librefuse:
            # librefuse has one fuse_file_info layout for all API versions: fh_old still exists (removed in FUSE 3),
            # writepage is a bitfield and poll_events exists (both as in FUSE 3).
            # https://github.com/NetBSD/src/blob/netbsd-11/lib/librefuse/fuse.h#L100-L129
            _fuse_file_info_fields_ = [
                ('flags', ctypes.c_int32),
                ('fh_old', ctypes.c_uint32),
                ('writepage', ctypes.c_uint32, 1),
                ('direct_io', ctypes.c_uint32, 1),
                ('keep_cache', ctypes.c_uint32, 1),
                ('flush', ctypes.c_uint32, 1),
                ('nonseekable', ctypes.c_uint32, 1),
                ('flock_release', ctypes.c_uint32, 1),
                ('cache_readdir', ctypes.c_uint32, 1),
                # As in fuse.h: 7 + 26 bits do not fit into 32 bits, so padding starts a new 32-bit unit (as in C).
                ('padding', ctypes.c_uint32, 26),
                ('fh', ctypes.c_uint64),
                ('lock_owner', ctypes.c_uint64),
                ('poll_events', ctypes.c_uint32),
            ]
        elif fuse_version_major == 2:
            _fh_old_type = (
                ctypes.c_uint if _system in ('OpenBSD', 'Windows') or _system.startswith('CYGWIN') else ctypes.c_ulong
            )
            _fuse_file_info_fields_ = [
                ('flags', ctypes.c_int),
                ('fh_old', _fh_old_type),
                ('writepage', ctypes.c_int),
                ('direct_io', ctypes.c_uint, 1),  # Introduced in libfuse 2.4
                ('keep_cache', ctypes.c_uint, 1),  # Introduced in libfuse 2.4
                ('flush', ctypes.c_uint, 1),  # Introduced in libfuse 2.6
            ]
            if _system == 'OpenBSD':
                # OpenBSD announces FUSE 2.6 but has nonseekable and flock_release after 27 padding bits.
                _fuse_file_info_fields_ += [
                    ('nonseekable', ctypes.c_uint, 1),
                    ('__padd', ctypes.c_uint, 27),
                    ('flock_release', ctypes.c_uint, 1),
                ]
            else:
                if fuse_version_minor >= 8:
                    _fuse_file_info_fields_ += [('nonseekable', ctypes.c_uint, 1)]  # Introduced in libfuse 2.8
                if fuse_version_minor >= 9:
                    _fuse_file_info_fields_ += [('flock_release', ctypes.c_uint, 1)]  # Introduced in libfuse 2.9
                flag_bits = sum(field[2] for field in _fuse_file_info_fields_ if len(field) == 3)
                _fuse_file_info_fields_ += [('padding', ctypes.c_uint, 32 - flag_bits)]
            _fuse_file_info_fields_ += [
                ('fh', ctypes.c_uint64),
                ('lock_owner', ctypes.c_uint64),
            ]
        elif fuse_version_major == 3:
            _fuse_file_info_fields_ = [('flags', _fuse_int32)]

            # Bit flag types were changed from unsigned int to uint32_t in libfuse 3.17,
            # but as far as I understand this change does not matter because it is only 1 bit.

            _fuse_file_info_fields_bitfield = [
                ('writepage', _fuse_uint32, 1),
                ('direct_io', _fuse_uint32, 1),
                ('keep_cache', _fuse_uint32, 1),
            ]
            # Introduced in 3.14.1, not 3.14.0, and its placement is an API-incompatible change / bug!
            # https://github.com/libfuse/libfuse/issues/1029
            if (3, 14, 1) <= fuse_version < (3, 17, 1):
                _fuse_file_info_fields_bitfield += [
                    ('parallel_direct_writes', _fuse_uint32, 1),
                ]
            _fuse_file_info_fields_bitfield += [
                ('flush', _fuse_uint32, 1),
                ('nonseekable', _fuse_uint32, 1),
                ('flock_release', _fuse_uint32, 1),
            ]
            if fuse_version_minor >= 5:
                _fuse_file_info_fields_bitfield += [('cache_readdir', ctypes.c_uint, 1)]
            if fuse_version_minor >= 11:
                _fuse_file_info_fields_bitfield += [('noflush', ctypes.c_uint, 1)]
            if fuse_version >= (3, 17, 1):
                _fuse_file_info_fields_bitfield += [
                    ('parallel_direct_writes', _fuse_uint32, 1),
                ]
            if fuse_version >= (3, 18, 3) and not _librefuse:
                _fuse_file_info_fields_bitfield += [
                    ('kill_suidgid', _fuse_uint32, 1),
                ]

            _fuse_file_info_flag_count = sum(x[2] for x in _fuse_file_info_fields_bitfield)
            assert _fuse_file_info_flag_count < ctypes.sizeof(_fuse_uint32) * 8

            _fuse_file_info_fields_ += _fuse_file_info_fields_bitfield
            _fuse_file_info_fields_ += [
                ('padding', _fuse_uint32, ctypes.sizeof(_fuse_uint32) * 8 - _fuse_file_info_flag_count),
                ('padding2', _fuse_uint32),
            ]
            # https://github.com/libfuse/libfuse/pull/1038#discussion_r1775112524
            # https://github.com/libfuse/libfuse/pull/1081
            # This padding did always exist because fh was aligned to an offset modulo 8 B,
            # but libfuse 3.17 made this explicit and I'm not fully sure how ctypes behaves.
            if fuse_version >= (3, 17, 1):
                _fuse_file_info_fields_ += [('padding3', _fuse_uint32)]

            _fuse_file_info_fields_ += [
                ('fh', ctypes.c_uint64),
                ('lock_owner', ctypes.c_uint64),
            ]
            if fuse_version >= (3, 17, 1):
                _fuse_file_info_fields_ += [
                    ('poll_events', ctypes.c_uint32),
                    ('backing_id', ctypes.c_int32),
                    ('compat_flags', ctypes.c_uint64),
                    ('reserved', ctypes.c_uint64 * 2),
                ]
            else:
                _fuse_file_info_fields_ += [('poll_events', _fuse_uint32)]

        class fuse_file_info(ctypes.Structure):
            _fields_ = _fuse_file_info_fields_

        if _librefuse:
            if ctypes.alignment(ctypes.c_uint64) == 8:
                assert ctypes.sizeof(fuse_file_info) == 40
        elif ctypes.sizeof(ctypes.c_int) == 4 and fuse_version >= (3, 17, 1):
            assert ctypes.sizeof(fuse_file_info) == 64

        class fuse_context(ctypes.Structure):
            _fields_ = [
                ('fuse', ctypes.c_void_p),
                ('uid', c_uid_t),
                ('gid', c_gid_t),
                ('pid', c_pid_t),
                ('private_data', ctypes.c_void_p),
            ]
            # OpenBSD announces 2.6, but still has the umask struct member.
            if fuse_version_major == 3 or (fuse_version_major == 2 and fuse_version_minor >= 8) or _system == 'OpenBSD':
                _fields_ += [
                    # Added in 2.8. Note that this is an ABI break because programs compiled against 2.7
                    # will allocate a smaller struct leading to out-of-bound accesses when used for a 2.8
                    # shared library! It shouldn't hurt the other way around to have a larger struct than
                    # the shared library expects. The newer members will simply be ignored.
                    ('umask', c_mode_t),
                ]

        # FUSE_BUF_IS_FD    = (1 << 1),
        # FUSE_BUF_FD_SEEK  = (1 << 2),
        # FUSE_BUF_FD_RETRY = (1 << 3),
        fuse_buf_flags = ctypes.c_int

        class fuse_buf(ctypes.Structure):
            _fields_ = [
                ('size', ctypes.c_size_t),
                ('flags', fuse_buf_flags),
                ('mem', ctypes.c_void_p),
                ('fd', ctypes.c_int),
                ('pos', c_off_t),
            ]
            if fuse_version >= (3, 17, 1) and not _librefuse:
                _fields_ += [('mem_size', ctypes.c_size_t)]

        class fuse_bufvec(ctypes.Structure):
            _fields_ = [
                ('count', ctypes.c_size_t),
                ('idx', ctypes.c_size_t),
                ('off', ctypes.c_size_t),
                ('buf', fuse_buf * 1),  # Inline struct fuse_buf buf[1], not a pointer.
            ]

        if TYPE_CHECKING:
            fuse_fi_p = ctypes._Pointer[fuse_file_info]  # noqa: W212
            c_stat_p = ctypes._Pointer[c_stat]  # noqa: W212
            c_statvfs_p = ctypes._Pointer[c_statvfs]  # noqa: W212
            c_utimbuf_p = ctypes._Pointer[c_utimbuf]  # noqa: W212
            c_timespec_p = ctypes._Pointer[c_timespec]  # noqa: W212
            fuse_bufvec_p = ctypes._Pointer[fuse_bufvec]  # noqa: W212
            fuse_bufvec_pp = ctypes._Pointer[fuse_bufvec_p]  # noqa: W212
        else:
            fuse_fi_p = ctypes.POINTER(fuse_file_info)
            c_stat_p = ctypes.POINTER(c_stat)
            c_statvfs_p = ctypes.POINTER(c_statvfs)
            c_utimbuf_p = ctypes.POINTER(c_utimbuf)
            c_timespec_p = ctypes.POINTER(c_timespec)
            fuse_bufvec_p = ctypes.POINTER(fuse_bufvec)
            fuse_bufvec_pp = ctypes.POINTER(fuse_bufvec_p)

        # fuse_conn_info struct as defined and documented in fuse_common.h
        _fuse_conn_info_fields: list[FieldsEntry] = [
            ('proto_major', ctypes.c_uint),
            ('proto_minor', ctypes.c_uint),
        ]
        # librefuse has one fuse_conn_info layout for all API versions, containing the FUSE 2 and FUSE 3 members.
        # https://github.com/NetBSD/src/blob/netbsd-11/lib/librefuse/fuse.h
        if fuse_version_major == 2 or _librefuse:
            _fuse_conn_info_fields += [('async_read', _fuse_uint32)]
        _fuse_conn_info_fields += [('max_write', _fuse_uint32)]
        if fuse_version_major == 3 or _librefuse:
            _fuse_conn_info_fields += [('max_read', _fuse_uint32)]
        _fuse_conn_info_fields += [('max_readahead', _fuse_uint32)]
        if _system == 'Darwin' and fuse_version_major == 2:
            _fuse_conn_info_fields += [('enable', _fuse_uint32)]  # TODO: is a bitfield
        if (
            fuse_version_major == 3
            or _librefuse
            or _system == 'OpenBSD'
            or (fuse_version_major == 2 and fuse_version_minor >= 8)
        ):
            _fuse_conn_info_fields += [
                ('capable', _fuse_uint32),  # Added in 2.8
                ('want', _fuse_uint32),  # Added in 2.8
            ]
        # OpenBSD advertises FUSE 2.6 but has the full layout of a newer libfuse.
        _conn_info_minor = 9 if _system == 'OpenBSD' else fuse_version_minor
        if _librefuse or fuse_version_major == 3 or (fuse_version_major == 2 and _conn_info_minor >= 9):
            _fuse_conn_info_fields += [
                ('max_background', _fuse_uint32),  # Added in 2.9
                ('congestion_threshold', _fuse_uint32),  # Added in 2.9
            ]
        if fuse_version_major == 2 and not _librefuse:
            _fuse_conn_info_fields += [('reserved', _fuse_uint32 * (32 - len(_fuse_conn_info_fields)))]
        elif fuse_version_major == 3 or _librefuse:
            _fuse_conn_info_fields += [('time_gran', _fuse_uint32)]
            if fuse_version < (3, 17, 1) or _librefuse:
                _fuse_conn_info_fields += [('reserved', _fuse_uint32 * 22)]
            else:
                _fuse_conn_info_fields += [
                    ('max_backing_stack_depth', ctypes.c_uint32),
                    ('no_interrupt', ctypes.c_uint32, 1),
                    ('padding', ctypes.c_uint32, 31),
                    ('capable_ext', ctypes.c_uint64),
                    ('want_ext', ctypes.c_uint64),
                ]
                if _system == 'Darwin':
                    _fuse_conn_info_fields += [
                        ('capable_darwin', ctypes.c_uint64),
                        ('want_darwin', ctypes.c_uint64),
                    ]
                if fuse_version >= (3, 18, 0):
                    _fuse_conn_info_fields += [
                        ('request_timeout', ctypes.c_uint16),
                        ('reserved', ctypes.c_uint16 * 31),
                    ]
                else:
                    _fuse_conn_info_fields += [('reserved', ctypes.c_uint32 * 16)]

        has_want_ext = any(field[0] == 'want_ext' for field in _fuse_conn_info_fields)

        # Note that these are libfuse's FUSE_CAP_* values and NOT the kernel's FUSE_* values, which
        # differ for some flags, e.g., POSIX_ACL is bit 19 in libfuse but bit 20 in <linux/fuse.h>.
        # https://github.com/torvalds/linux/blob/v7.2/include/uapi/linux/fuse.h#L452-L497
        # libfuse translates between the two.
        # https://github.com/libfuse/libfuse/blob/fuse-3.18.3/include/fuse_common.h#L185-L521
        # fmt:off
        libfusecapability_bits: dict[FuseCapability, int] = {
            # libfuse 2.9.9 capabilities
            FuseCapability.ASYNC_READ           : 1 << 0,
            FuseCapability.POSIX_LOCKS          : 1 << 1,
            FuseCapability.ATOMIC_O_TRUNC       : 1 << 3,
            FuseCapability.EXPORT_SUPPORT       : 1 << 4,
            FuseCapability.BIG_WRITES           : 1 << 5,
            FuseCapability.DONT_MASK            : 1 << 6,
            FuseCapability.SPLICE_WRITE         : 1 << 7,
            FuseCapability.SPLICE_MOVE          : 1 << 8,
            FuseCapability.SPLICE_READ          : 1 << 9,
            FuseCapability.FLOCK_LOCKS          : 1 << 10,
            FuseCapability.IOCTL_DIR            : 1 << 11,
            # libfuse 3.0+ capabilities
            FuseCapability.AUTO_INVAL_DATA      : 1 << 12,
            FuseCapability.READDIRPLUS          : 1 << 13,
            FuseCapability.READDIRPLUS_AUTO     : 1 << 14,
            FuseCapability.ASYNC_DIO            : 1 << 15,
            FuseCapability.WRITEBACK_CACHE      : 1 << 16,
            FuseCapability.NO_OPEN_SUPPORT      : 1 << 17,
            FuseCapability.PARALLEL_DIROPS      : 1 << 18,
            FuseCapability.POSIX_ACL            : 1 << 19,
            FuseCapability.HANDLE_KILLPRIV      : 1 << 20,
            # libfuse 3.5+ capabilities
            FuseCapability.HANDLE_KILLPRIV_V2   : 1 << 21,
            FuseCapability.CACHE_SYMLINKS       : 1 << 23,
            FuseCapability.NO_OPENDIR_SUPPORT   : 1 << 24,
            FuseCapability.EXPLICIT_INVAL_DATA  : 1 << 25,
            FuseCapability.EXPIRE_ONLY          : 1 << 26,
            FuseCapability.SETXATTR_EXT         : 1 << 27,
            FuseCapability.DIRECT_IO_ALLOW_MMAP : 1 << 28,
            FuseCapability.PASSTHROUGH          : 1 << 29,
            FuseCapability.NO_EXPORT_SUPPORT    : 1 << 30,
            FuseCapability.OVER_IO_URING        : 1 << 31,
            # libfuse 3.19+ capabilities that require libfuse 3.17+ the 64-bit want_ext field!
            FuseCapability.ALLOW_IDMAP          : 1 << 32,
            FuseCapability.SECURITY_CTX         : 1 << 33,
            FuseCapability.IO_URING_BUFPOOL     : 1 << 34,
        }
        # libfuse 2.8+ defines the 'capable' and 'want' members and the flags up to FUSE_CAP_IOCTL_DIR.
        libfuse2capability_bits: dict[FuseCapability, int] = {
            capability: flag for capability, flag in libfusecapability_bits.items() if flag <= (1 << 11)
        }
        # libfuse 3 removed FUSE_CAP_BIG_WRITES because it is always enabled.
        # We don't have to replicate any libfuse minor version capability differences. Libfuse can check that itself.
        # Flags beyond bit 31 exist only since libfuse 3.17, which added the 64-bit 'capable_ext'/'want_ext' members,
        # and cannot be represented without them, so do not declare them when has_want_ext is false, i.e., before 3.17.
        libfuse3capability_bits: dict[FuseCapability, int] = {
            capability: flag
            for capability, flag in libfusecapability_bits.items()
            if capability is not FuseCapability.BIG_WRITES and (has_want_ext or flag < 1 << 32)
        }
        # librefuse defines the flags up to FUSE_CAP_HANDLE_KILLPRIV plus these two with libfuse2-compatible bits.
        # https://github.com/NetBSD/src/blob/netbsd-11/lib/librefuse/fuse.h#L143-L164
        librefusecapability_bits: dict[FuseCapability, int] = {
            **{capability: flag for capability, flag in libfusecapability_bits.items() if flag <= (1 << 20)},
            FuseCapability.CACHE_SYMLINKS       : 1 << 23,
            FuseCapability.NO_OPENDIR_SUPPORT   : 1 << 24,
        }
        # macFUSE is based on libfuse 2 and reuses the bits 23 to 31 for Apple-specific features.
        # https://github.com/macfuse/library/blob/master/include/fuse_common.h#L163-L184
        macfusecapability_bits: dict[FuseCapability, int] = {
            **libfuse2capability_bits,
            FuseCapability.ACCESS_EXTENDED      : 1 << 23,  # CACHE_SYMLINKS in libfuse
            FuseCapability.NODE_RWLOCK          : 1 << 24,  # NO_OPENDIR_SUPPORT in libfuse
            FuseCapability.RENAME_SWAP          : 1 << 25,
            FuseCapability.RENAME_EXCL          : 1 << 26,
            FuseCapability.ALLOCATE             : 1 << 27,
            FuseCapability.EXCHANGE_DATA        : 1 << 28,
            FuseCapability.CASE_INSENSITIVE     : 1 << 29,
            FuseCapability.VOL_RENAME           : 1 << 30,
            FuseCapability.XTIMES               : 1 << 31,
        }
        # WinFsp defines the flags up to FUSE_CAP_DONT_MASK (bit 6), the FSP-specific flags at 21-24.
        # Also reserves ALLOCATE, EXCHANGE_DATA, VOL_RENAME, XTIMES for OSXFUSE but does not use those flag.
        # Even though it reserves from for OSXFUSE, there are still clashes with macfuse.
        # https://github.com/winfsp/winfsp/blob/release/1.12/inc/fuse/fuse_common.h#L42-L58
        winfspcapability_bits: dict[FuseCapability, int] = {
            FuseCapability.ASYNC_READ           : 1 << 0,
            FuseCapability.POSIX_LOCKS          : 1 << 1,
            FuseCapability.ATOMIC_O_TRUNC       : 1 << 3,
            FuseCapability.EXPORT_SUPPORT       : 1 << 4,
            FuseCapability.BIG_WRITES           : 1 << 5,
            FuseCapability.DONT_MASK            : 1 << 6,
            # TODO: Add and test support for this and then reuse READDIRPLUS instead of a Windows-custom capability.
            # FuseCapability.READDIR_PLUS         : 1 << 21,
            FuseCapability.READ_ONLY            : 1 << 22,
            FuseCapability.STAT_EX              : 1 << 23,
            FuseCapability.DELETE_ACCESS        : 1 << 24,
            FuseCapability.ALLOCATE             : 1 << 27,
            FuseCapability.EXCHANGE_DATA        : 1 << 28,
            FuseCapability.CASE_INSENSITIVE     : 1 << 29,
            FuseCapability.VOL_RENAME           : 1 << 30,
            FuseCapability.XTIMES               : 1 << 31,
        }
        # fmt:on

        if _system == 'Windows' or _system.startswith('CYGWIN'):
            capability_bits: dict[FuseCapability, int] = winfspcapability_bits
        elif _librefuse:
            capability_bits = librefusecapability_bits
        elif _system == 'Darwin':
            capability_bits = macfusecapability_bits
        elif fuse_version_major >= 3:
            capability_bits = libfuse3capability_bits
        else:
            capability_bits = libfuse2capability_bits

        # https://github.com/libfuse/libfuse/pull/1081/commits/24f5b129c4e1b03ebbd05ac0c7673f306facea1ak
        class fuse_conn_info(ctypes.Structure):  # Added in 2.6 (ABI break of "init" from 2.5->2.6)
            # The members are defined via '_fields_', which pylint cannot see.
            # Only the methods below access them on an object whose type pylint knows.
            # Everywhere else they are accessed via a pointer's '.contents', which pylint treats as Any.
            # pylint: disable=no-member
            _fields_ = _fuse_conn_info_fields
            _CAPABILITY_BITS: dict[FuseCapability, int]
            _HAS_WANT_EXT: bool
            _set_feature_flag: Any
            _unset_feature_flag: Any
            _get_feature_flag: Any

            def _capable_bits(self) -> int:
                return self.capable_ext if type(self)._HAS_WANT_EXT else getattr(self, 'capable', 0)

            def is_capable(self, capability: FuseCapability) -> bool:
                '''
                Return whether the kernel announced the given capability as supported.

                This mirrors fuse_get_feature_flag(), i.e., it only reflects 'capable', and returns False
                for a capability that the loaded implementation does not define with this meaning.
                '''
                flag = type(self)._CAPABILITY_BITS.get(capability)
                if flag is None:
                    return False

                if type(self)._get_feature_flag is not None:
                    return bool(type(self)._get_feature_flag(ctypes.pointer(self), flag))
                return (self._capable_bits() & flag) == flag

            def enable_capability(self, capability: FuseCapability) -> bool:
                '''
                Request the given capability to be enabled, mirroring fuse_set_feature_flag().

                Returns False without changing anything if the loaded implementation does not define the
                capability with this meaning or if the kernel is not capable of it. Requesting a feature
                that the kernel does not support would make libfuse abort the mount with EPROTO.
                '''
                flag = type(self)._CAPABILITY_BITS.get(capability)
                if flag is None:
                    return False

                # Use libfuse's helper when this is the real struct from the init callback because it also
                # keeps libfuse's internal state in sync. The helper locates the enclosing session via
                # container_of() and would corrupt memory for a standalone struct, e.g., in a test, so write
                # both members directly then, which is equivalent because libfuse only converts 'want' if
                # exactly one of both was changed (see fuse_convert_to_conn_want_ext).
                pointer = getattr(self, '_fuse_session_pointer', None)
                if pointer is not None and type(self)._set_feature_flag is not None:
                    return bool(type(self)._set_feature_flag(pointer, flag))
                # _capable_bits() returns 0 when the struct has no capability fields, e.g., FUSE 2.7.
                if (self._capable_bits() & flag) != flag:
                    return False

                self.want |= flag & 0xFFFF_FFFF  # Because legacy 'want' is only 32-bit
                if type(self)._HAS_WANT_EXT:
                    self.want_ext |= flag
                return True

            def disable_capability(self, capability: FuseCapability) -> None:
                '''Request the given capability to be disabled, mirroring fuse_unset_feature_flag().'''
                flag = type(self)._CAPABILITY_BITS.get(capability)
                if flag is None:
                    return

                pointer = getattr(self, '_fuse_session_pointer', None)
                if pointer is not None and type(self)._unset_feature_flag is not None:
                    type(self)._unset_feature_flag(pointer, flag)
                    return

                # See enable_capability() for why the members are written directly in the fallback.
                if not hasattr(self, 'want'):
                    return
                self.want &= ~flag & 0xFFFF_FFFF  # Because legacy 'want' is only 32-bit
                if type(self)._HAS_WANT_EXT:
                    self.want_ext &= ~flag

        if fuse_version >= (3, 17, 1) and not _librefuse:
            expected_conn_info_size = 144 if _system == 'Darwin' else 128
            assert ctypes.sizeof(fuse_conn_info) == expected_conn_info_size

        fuse_conn_info._CAPABILITY_BITS = capability_bits
        fuse_conn_info._HAS_WANT_EXT = has_want_ext

        # libfuse >= 3.17.3 exports these helpers, which set/unset a capability in 'want_ext' and keep libfuse's
        # internal bookkeeping in sync. They locate the enclosing session via container_of() and may therefore only
        # be called with the real, session-embedded struct. FUSE._init marks that struct before handing it to
        # 'init_with_config'. 'enable'/'disable' fall back to writing 'want' and 'want_ext' directly for a
        # fuse_conn_info that is not embedded in a session, e.g., in a test.
        # Only look them up for libfuse 3.17+, where 'want_ext' and hence these helpers exist.
        # This also avoids resolving definitely undefined symbols on libfuse 2 / macFUSE and on libfuse 3 < 3.17.
        # I encountered some weird error on macos-14 without this!
        # > dyld[3593]: Assertion failed: (_usedCount < _allocCount), function push_back, file Array.h, line 64.
        _fuse_set_feature_flag = None
        _fuse_unset_feature_flag = None
        _fuse_get_feature_flag = None
        if (_libfuse := context.libfuse) is not None and context.has_feature_flags:
            _fuse_set_feature_flag = getattr(_libfuse, 'fuse_set_feature_flag', None)
            _fuse_unset_feature_flag = getattr(_libfuse, 'fuse_unset_feature_flag', None)
            _fuse_get_feature_flag = getattr(_libfuse, 'fuse_get_feature_flag', None)

        if _fuse_set_feature_flag is not None:
            _fuse_set_feature_flag.argtypes = [ctypes.POINTER(fuse_conn_info), ctypes.c_uint64]
            _fuse_set_feature_flag.restype = ctypes.c_bool
        if _fuse_unset_feature_flag is not None:
            _fuse_unset_feature_flag.argtypes = [ctypes.POINTER(fuse_conn_info), ctypes.c_uint64]
            _fuse_unset_feature_flag.restype = None
        if _fuse_get_feature_flag is not None:
            _fuse_get_feature_flag.argtypes = [ctypes.POINTER(fuse_conn_info), ctypes.c_uint64]
            _fuse_get_feature_flag.restype = ctypes.c_bool

        fuse_conn_info._set_feature_flag = _fuse_set_feature_flag
        fuse_conn_info._unset_feature_flag = _fuse_unset_feature_flag
        fuse_conn_info._get_feature_flag = _fuse_get_feature_flag

        if _libfuse is not None:
            _libfuse.fuse_get_context.restype = ctypes.POINTER(fuse_context)

        # FUSE 3-only struct for second init argument defined in fuse.h.
        # If a FUSE 2 method is loaded but 'init_with_config' overridden,
        # then this argument will only be zero-initialized and should be ignored.
        # 3.0.0 -> 3.10.5: no change
        # 3.10.5 -> 3.11.0: no_rofd_flush was added in the middle causing an ABI break
        # 3.11.0 -> 3.13.1: no change
        # 3.13.1 -> 3.14.1: parallel_direct_writes was added in the middle causing an ABI break
        # 3.14.1 -> 3.16.2: no change
        # 3.16.2 -> 3.17.0: Changed all types to uint32_t, added reserved bytes, reverted order to 3.10.
        # https://github.com/libfuse/libfuse/pull/1081
        _fuse_config_fields_: list[FieldsEntry] = [
            ('set_gid', _fuse_int32),
            ('gid', _fuse_uint32),
            ('set_uid', _fuse_int32),
            ('uid', _fuse_uint32),
            ('set_mode', _fuse_int32),
            ('umask', _fuse_uint32),
            ('entry_timeout', ctypes.c_double),
            ('negative_timeout', ctypes.c_double),
            ('attr_timeout', ctypes.c_double),
            ('intr', _fuse_int32),
            ('intr_signal', _fuse_int32),
            ('remember', _fuse_int32),
            ('hard_remove', _fuse_int32),
            ('use_ino', _fuse_int32),
            ('readdir_ino', _fuse_int32),
            ('direct_io', _fuse_int32),
            ('kernel_cache', _fuse_int32),
            ('auto_cache', _fuse_int32),
        ]
        if fuse_version_major == 3:
            # Adding this member in the middle of the struct was an ABI-incompatible change! librefuse has
            # one fuse_config layout for all API versions, i.e. none of the version-dependent members below.
            if fuse_version_minor >= 11 and fuse_version_minor < 17 and not _librefuse:
                _fuse_config_fields_ += [('no_rofd_flush', ctypes.c_int)]

            _fuse_config_fields_ += [
                ('ac_attr_timeout_set', _fuse_int32),
                ('ac_attr_timeout', ctypes.c_double),
                # If this option is given the file-system handlers for the
                # following operations will not receive path information:
                # read, write, flush, release, fallocate, fsync, readdir,
                # releasedir, fsyncdir, lock, ioctl and poll.
                #
                # For the truncate, getattr, chmod, chown and utimens
                # operations the path will be provided only if the struct
                # fuse_file_info argument is NULL.
                ('nullpath_ok', _fuse_int32),
            ]

            # Another ABI break as discussed here: https://lists.debian.org/debian-devel/2024/03/msg00278.html
            # The break was in 3.14.1, not 3.14.0. The hotfix version from fuse_pkgversion() distinguishes them.
            if (3, 14, 1) <= fuse_version < (3, 17, 1) and not _librefuse:
                _fuse_config_fields_ += [('parallel_direct_writes', ctypes.c_int)]

            if not _librefuse:
                _fuse_config_fields_ += [
                    ('show_help', _fuse_int32),
                    ('modules', ctypes.c_char_p),
                    ('debug', _fuse_int32),
                ]

            if fuse_version_minor >= 17 and not _librefuse:
                _fuse_config_fields_ += [
                    ('fmask', ctypes.c_uint32),
                    ('dmask', ctypes.c_uint32),
                    ('no_rofd_flush', ctypes.c_int32),
                    ('parallel_direct_writes', ctypes.c_int32),
                    ('flags', ctypes.c_uint32),
                    ('reserved', ctypes.c_uint64 * 48),
                ]

        class fuse_config(ctypes.Structure):
            _fields_ = _fuse_config_fields_

        fuse_pollhandle_p = ctypes.c_void_p  # Not exposed to API

        _fuse_operations_fields_readlink_getdir: list[FieldsEntry] = [
            ('readlink', CFUNCTYPE(c_int, c_char_p, c_byte_p, c_size_t)),
            ('getdir', c_void_p),  # Deprecated, use readdir
        ]
        if _system == 'Windows' or _system.startswith('CYGWIN'):
            # WinFsp and cygfuse have getdir before readlink (libfuse 2 has readlink before getdir), see struct
            # fuse_operations in https://github.com/winfsp/winfsp/blob/master/inc/fuse/fuse.h
            # With the wrong order, WinFsp does not find readlink and shows all symlinks as regular files.
            _fuse_operations_fields_readlink_getdir.reverse()

        # These are unchanged in FUSE 3 and therefore nice to have separate to reduce duplication.
        _fuse_operations_fields_mknod_to_symlink = [
            ('mknod', CFUNCTYPE(c_int, c_char_p, c_mode_t, c_dev_t)),
            ('mkdir', CFUNCTYPE(c_int, c_char_p, c_mode_t)),
            ('unlink', CFUNCTYPE(c_int, c_char_p)),
            ('rmdir', CFUNCTYPE(c_int, c_char_p)),
            ('symlink', CFUNCTYPE(c_int, c_char_p, c_char_p)),
        ]
        _fuse_operations_fields_open_to_removexattr = [
            ('open', CFUNCTYPE(c_int, c_char_p, fuse_fi_p)),
            ('read', CFUNCTYPE(c_int, c_char_p, c_byte_p, c_size_t, c_off_t, fuse_fi_p)),
            ('write', CFUNCTYPE(c_int, c_char_p, c_byte_p, c_size_t, c_off_t, fuse_fi_p)),
            ('statfs', CFUNCTYPE(c_int, c_char_p, c_statvfs_p)),
            ('flush', CFUNCTYPE(c_int, c_char_p, fuse_fi_p)),
            ('release', CFUNCTYPE(c_int, c_char_p, fuse_fi_p)),
            ('fsync', CFUNCTYPE(c_int, c_char_p, c_int, fuse_fi_p)),
            ('setxattr', setxattr_t),
            ('getxattr', getxattr_t),
            ('listxattr', CFUNCTYPE(c_int, c_char_p, c_byte_p, c_size_t)),
            ('removexattr', CFUNCTYPE(c_int, c_char_p, c_char_p)),
        ]
        _fuse_operations_fields_2_8 = [
            ('poll', CFUNCTYPE(c_int, c_char_p, fuse_fi_p, fuse_pollhandle_p, POINTER(c_uint))),
        ]
        _fuse_operations_fields_2_9 = [
            ('write_buf', CFUNCTYPE(c_int, c_char_p, fuse_bufvec_p, c_off_t, fuse_fi_p)),
            ('read_buf', CFUNCTYPE(c_int, c_char_p, fuse_bufvec_pp, c_size_t, c_off_t, fuse_fi_p)),
            ('flock', CFUNCTYPE(c_int, c_char_p, fuse_fi_p, c_int)),
        ]
        _fuse_operations_fields_2_9_1 = [
            ('fallocate', CFUNCTYPE(c_int, c_char_p, c_int, c_off_t, c_off_t, fuse_fi_p)),
        ]

        if fuse_version_major == 2:
            _fuse_operations_fields: list[FieldsEntry] = [
                ('getattr', CFUNCTYPE(c_int, c_char_p, c_stat_p)),
                *_fuse_operations_fields_readlink_getdir,
                *_fuse_operations_fields_mknod_to_symlink,
                ('rename', CFUNCTYPE(c_int, c_char_p, c_char_p)),
                ('link', CFUNCTYPE(c_int, c_char_p, c_char_p)),
                ('chmod', CFUNCTYPE(c_int, c_char_p, c_mode_t)),
                ('chown', CFUNCTYPE(c_int, c_char_p, c_uid_t, c_gid_t)),
                ('truncate', CFUNCTYPE(c_int, c_char_p, c_off_t)),
                ('utime', c_void_p),  # Deprecated, use utimens
                *_fuse_operations_fields_open_to_removexattr,
            ]
            if fuse_version_minor >= 3:
                _fuse_operations_fields += [
                    ('opendir', CFUNCTYPE(c_int, c_char_p, fuse_fi_p)),
                    (
                        'readdir',
                        CFUNCTYPE(
                            c_int,
                            c_char_p,
                            c_void_p,
                            CFUNCTYPE(c_int, c_void_p, c_char_p, c_stat_p, c_off_t),
                            c_off_t,
                            fuse_fi_p,
                        ),
                    ),
                    ('releasedir', CFUNCTYPE(c_int, c_char_p, fuse_fi_p)),
                    ('fsyncdir', CFUNCTYPE(c_int, c_char_p, c_int, fuse_fi_p)),
                    ('init', CFUNCTYPE(c_void_p, POINTER(fuse_conn_info))),
                    ('destroy', CFUNCTYPE(None, c_void_p)),
                ]
            if fuse_version_minor >= 5:
                _fuse_operations_fields += [
                    ('access', CFUNCTYPE(c_int, c_char_p, c_int)),
                    ('create', CFUNCTYPE(c_int, c_char_p, c_mode_t, fuse_fi_p)),
                    ('ftruncate', CFUNCTYPE(c_int, c_char_p, c_off_t, fuse_fi_p)),
                    ('fgetattr', CFUNCTYPE(c_int, c_char_p, c_stat_p, fuse_fi_p)),
                ]
            if fuse_version_minor >= 6:
                _fuse_operations_fields += [
                    ('lock', CFUNCTYPE(c_int, c_char_p, fuse_fi_p, c_int, POINTER(c_flock_t))),
                    ('utimens', CFUNCTYPE(c_int, c_char_p, c_timespec_p)),
                    ('bmap', CFUNCTYPE(c_int, c_char_p, c_size_t, c_uint64_p)),
                ]
            if fuse_version_minor >= 8:
                _fuse_operations_fields += [('flag_nullpath_ok', c_uint, 1)]
                if fuse_version_minor >= 9 or _system == 'Windows' or _system.startswith('CYGWIN'):
                    _fuse_operations_fields += [
                        ('flag_nopath', c_uint, 1),
                        ('flag_utime_omit_ok', c_uint, 1),
                        ('flag_reserved', c_uint, 29),
                    ]
                else:
                    _fuse_operations_fields += [('flag_reserved', c_uint, 31)]
                _fuse_operations_fields += [
                    ('ioctl', CFUNCTYPE(c_int, c_char_p, c_uint, c_void_p, fuse_fi_p, c_uint, c_void_p)),
                    *_fuse_operations_fields_2_8,
                ]
            if fuse_version_minor >= 9 or _system == 'Windows' or _system.startswith('CYGWIN'):
                _fuse_operations_fields += _fuse_operations_fields_2_9
                if fuse_version >= (2, 9, 1) or _system in ('Windows', 'Darwin') or _system.startswith('CYGWIN'):
                    _fuse_operations_fields += _fuse_operations_fields_2_9_1
                if _system == 'Windows':
                    _fuse_operations_fields += [
                        ('getpath', c_void_p),
                        ('reserved01', c_void_p),
                        ('reserved02', c_void_p),
                        ('statfs_x', c_void_p),
                        ('setvolname', c_void_p),
                        ('exchange', c_void_p),
                        ('getxtimes', c_void_p),
                        ('setbkuptime', c_void_p),
                        ('setchgtime', c_void_p),
                        ('setcrtime', c_void_p),
                        ('chflags', c_void_p),
                        ('setattr_x', c_void_p),
                        ('fsetattr_x', c_void_p),
                    ]
                elif _system.startswith('CYGWIN'):
                    _fuse_operations_fields += [
                        ('reserved00', c_void_p),
                        ('reserved01', c_void_p),
                        ('reserved02', c_void_p),
                        ('statfs_x', c_void_p),
                        ('setvolname', c_void_p),
                        ('exchange', c_void_p),
                        ('getxtimes', c_void_p),
                        ('setbkuptime', c_void_p),
                        ('setchgtime', c_void_p),
                        ('setcrtime', c_void_p),
                        ('chflags', c_void_p),
                        ('setattr_x', c_void_p),
                        ('fsetattr_x', c_void_p),
                    ]
                elif _system == 'Darwin':
                    _fuse_operations_fields += [
                        ('reserved00', c_void_p),
                        ('monitor', c_void_p),
                        ('renamex', c_void_p),
                        ('statfs_x', c_void_p),
                        ('setvolname', c_void_p),
                        ('exchange', c_void_p),
                        ('getxtimes', c_void_p),
                        ('setbkuptime', c_void_p),
                        ('setchgtime', c_void_p),
                        ('setcrtime', c_void_p),
                        ('chflags', c_void_p),
                        ('setattr_x', c_void_p),
                        ('fsetattr_x', c_void_p),
                    ]
        elif fuse_version_major == 3:
            fuse_fill_dir_flags = ctypes.c_int  # The only flag in libfuse 3.16 is USE_FILL_DIR_PLUS = (1 << 1).
            fuse_fill_dir_t = CFUNCTYPE(c_int, c_void_p, c_char_p, c_stat_p, c_off_t, fuse_fill_dir_flags)

            fuse_readdir_flags = ctypes.c_int  # The only flag in libfuse 3.16 is FUSE_READDIR_PLUS = (1 << 0).

            # Generated bindings with:
            # gcc -fpreprocessed -dD -E -P -Wno-all -x c <( git show fuse-3.16.2:include/fuse.h ) 2>/dev/null |
            #   sed -nr '/struct fuse_operations/,$p' | sed -nr '0,/};/p' | sed -z 's|,\n *|, |g' |
            #   sed -r '
            #       s|const char [*]( ?[a-z_]+)?|ctypes.c_char_p|g;
            #       s|char [*]( ?[a-z_]+)?|c_byte_p|g;
            #       s|([( ])([a-z]+)_t( ?[a-z_]+)?|\1c_\2_t|g;
            #       s|([( ])unsigned int( ?[a-z_]+)?|\1ctypes.c_uint|g;
            #       s|([( ])int( ?[a-z_]+)?|\1ctypes.c_int|g;
            #       s|struct (fuse_[a-z_]+) [*][*]( ?[a-z_]+)?|ctypes.POINTER(ctypes.POINTER(\1))|g;
            #       s|struct (fuse_[a-z_]+) [*]( ?[a-z_]+)?|ctypes.POINTER(\1)|g;
            #       s|struct (stat(vfs)?) [*]( ?[a-z_]+)?|ctypes.POINTER(c_\1)|g;
            #       s|struct (flock) [*]( ?[a-z_]+)?|ctypes.POINTER(c_\1)|g;
            #       s|(u?int64)_t [*]( ?[a-z_]+)?|ctypes.POINTER(ctypes.c_\1)|g;
            #       s|void [*]( ?[a-z_]+)?|ctypes.c_void_p|g;
            #       s|const struct timespec tv[[]2[]]|c_utimbuf_p|g;
            #       s|enum ([a-z_]+)|\1|g;
            #       s|^ *||;
            #   ' |
            #   sed -r "s|(^[a-z_.]+) [(][*]([a-z_]+)[)] [(](.*);|('\2', ctypes.CFUNCTYPE(\1, \3),|; s|ctypes[.]||g;"
            # Then fix the remaining problems by using pylint and by comparing with the FUSE 2 version.
            #
            # Removed members: getdir, utime, ftruncate, fgetattr, flag_nullpath_ok, flag_nopath, flag_utime_omit_ok
            #  - The methods were not used by fusepy anyway.
            #  - The flags were not exposed to fusepy callers because the fuse_operations struct is created,
            #    given to fuse_main_real, and then forgotten about in FUSE.__init__.
            # Methods with changed arguments:
            #  - getattr, rename, chmod, chown, truncate, readdir, init, utimens, ioctl
            # fmt: off
            _fuse_operations_fields = [
                ('getattr', CFUNCTYPE(c_int, c_char_p, c_stat_p, fuse_fi_p)),                   # Added file info
                ('readlink', CFUNCTYPE(c_int, c_char_p, c_byte_p, c_size_t)),                   # Same as v2.9
                *_fuse_operations_fields_mknod_to_symlink,
                ('rename', CFUNCTYPE(c_int, c_char_p, c_char_p, c_uint)),                       # Added flags
                ('link', CFUNCTYPE(c_int, c_char_p, c_char_p)),                                 # Same as v2.9
                ('chmod', CFUNCTYPE(c_int, c_char_p, c_mode_t, fuse_fi_p)),                     # Added file info
                ('chown', CFUNCTYPE(c_int, c_char_p, c_uid_t, c_gid_t, fuse_fi_p)),             # Added file info
                ('truncate', CFUNCTYPE(c_int, c_char_p, c_off_t, fuse_fi_p)),                   # Added file info
                *_fuse_operations_fields_open_to_removexattr,
                ('opendir', CFUNCTYPE(c_int, c_char_p, fuse_fi_p)),                             # Same as v2.9
                ('readdir', CFUNCTYPE(
                    c_int, c_char_p, c_void_p, fuse_fill_dir_t, c_off_t, fuse_fi_p, fuse_readdir_flags)),  # Added flags
                ('releasedir', CFUNCTYPE(c_int, c_char_p, fuse_fi_p)),                          # Same as v2.9
                ('fsyncdir', CFUNCTYPE(c_int, c_char_p, c_int, fuse_fi_p)),                     # Same as v2.9
                ('init', CFUNCTYPE(c_void_p, POINTER(fuse_conn_info), POINTER(fuse_config))),   # Added config
                ('destroy', CFUNCTYPE(None, c_void_p)),                                         # Same as v2.9
                ('access', CFUNCTYPE(c_int, c_char_p, c_int)),                                  # Same as v2.9
                ('create', CFUNCTYPE(c_int, c_char_p, c_mode_t, fuse_fi_p)),                    # Same as v2.9
                ('lock', CFUNCTYPE(c_int, c_char_p, fuse_fi_p, c_int, POINTER(c_flock_t))),     # Same as v2.9
                ('utimens', CFUNCTYPE(c_int, c_char_p, c_timespec_p, fuse_fi_p)),               # Added file info
                ('bmap', CFUNCTYPE(c_int, c_char_p, c_size_t, c_uint64_p)),                     # Same as v2.9
                ('ioctl', CFUNCTYPE(                                                            # Argument type
                    c_int, c_char_p, c_int if fuse_version_minor < 5 else c_uint, c_void_p,
                    fuse_fi_p, c_uint, c_void_p)),
                *_fuse_operations_fields_2_8,
                *_fuse_operations_fields_2_9,
                *_fuse_operations_fields_2_9_1,
            ]
            # TODO: Add FUSE and Operations wrappers for copy_file_range and lseek. The callbacks are
            #       exposed here for libfuse 3.4+/3.8+, but defining one currently raises a
            #       missing-wrapper RuntimeError.
            if (fuse_version_major, fuse_version_minor) >= (3, 4):
                _fuse_operations_fields += [
                    (
                        'copy_file_range',                                                                 # New
                        CFUNCTYPE(
                            c_ssize_t, c_char_p, fuse_fi_p, c_off_t, c_char_p,
                            fuse_fi_p, c_off_t, c_size_t, c_int,
                        ),
                    ),
                ]
            if (fuse_version_major, fuse_version_minor) >= (3, 8):
                _fuse_operations_fields += [
                    ('lseek', CFUNCTYPE(c_off_t, c_char_p, c_off_t, c_int, fuse_fi_p)),                    # New
                ]
            if fuse_version_minor >= 18:
                _fuse_operations_fields += [
                    ('statx', c_void_p),  # Not supported, struct statx is not defined here.
                ]
            if fuse_version >= (3, 19, 0) and not _librefuse:
                _fuse_operations_fields += [
                    ('syncfs', CFUNCTYPE(c_int, c_char_p)),
                ]
            # fmt: on

        class fuse_operations(ctypes.Structure):
            _fields_ = _fuse_operations_fields

        self.c_dev_t = c_dev_t
        self.c_fsblkcnt_t = c_fsblkcnt_t
        self.c_fsfilcnt_t = c_fsfilcnt_t
        self.c_gid_t = c_gid_t
        self.c_mode_t = c_mode_t
        self.c_off_t = c_off_t
        self.c_pid_t = c_pid_t
        self.c_uid_t = c_uid_t
        self.c_timespec = c_timespec
        self.c_utimbuf = c_utimbuf
        self.c_stat = c_stat
        self.c_statvfs = c_statvfs
        self.c_flock_t = c_flock_t
        self.c_stat_p = c_stat_p
        self.c_statvfs_p = c_statvfs_p
        self.c_utimbuf_p = c_utimbuf_p
        self.c_timespec_p = c_timespec_p

        self.ENOTSUP = enotsup
        self._CAPABILITY_BITS = capability_bits
        self._HAS_WANT_EXT = has_want_ext
        self.setxattr_t = setxattr_t
        self.getxattr_t = getxattr_t
        self.fuse_file_info = fuse_file_info
        self.fuse_context = fuse_context
        self.fuse_buf_flags = fuse_buf_flags
        self.fuse_buf = fuse_buf
        self.fuse_bufvec = fuse_bufvec
        self.fuse_conn_info = fuse_conn_info
        self.fuse_config = fuse_config
        self.fuse_pollhandle_p = fuse_pollhandle_p
        self.fuse_operations = fuse_operations
        if _system == 'Windows' or _system.startswith('CYGWIN'):
            self.c_win_long = c_win_long
            self.c_win_ulong = c_win_ulong
        if fuse_version_major == 3:
            self.fuse_fill_dir_flags = fuse_fill_dir_flags
            self.fuse_fill_dir_t = fuse_fill_dir_t
            self.fuse_readdir_flags = fuse_readdir_flags


def _import_public_types(types: _FuseTypes) -> None:
    """Expose the generated ctypes classes so that they can be imported and pickled."""
    for name in dir(types):
        if name.startswith(('c_', 'fuse_')):
            ctype = getattr(types, name, None)
            if isinstance(ctype, type) and issubclass(ctype, ctypes.Structure):
                ctype.__module__ = __name__
                ctype.__qualname__ = name


_context = _FuseContext.from_runtime()
_types = _FuseTypes(_context)
_import_public_types(_types)

_libfuse = cast("ctypes.CDLL", _context.libfuse)
_libfuse_path = _libfuse._name
_system = _context.system
_machine = _context.machine
fuse_version_major, fuse_version_minor, _fuse_version_hotfix = _context.fuse_version
_FUSE_VERSION = _context.fuse_version
_librefuse = _context.librefuse

ENOTSUP = _types.ENOTSUP

# These are very platform-dependent C structs from system headers and should not have been exported
# or needed by implementations using mfusepy. They could have been made private via underscore, but
# for now leave them as is. The usual mfusepy API converts to/from these type via Python int or dicts.
c_dev_t = _types.c_dev_t
c_fsblkcnt_t = _types.c_fsblkcnt_t
c_fsfilcnt_t = _types.c_fsfilcnt_t
c_gid_t = _types.c_gid_t
c_mode_t = _types.c_mode_t
c_off_t = _types.c_off_t
c_pid_t = _types.c_pid_t
c_uid_t = _types.c_uid_t
c_timespec = _types.c_timespec
c_utimbuf = _types.c_utimbuf
c_stat = _types.c_stat
c_statvfs = _types.c_statvfs
c_flock_t = _types.c_flock_t
if TYPE_CHECKING:
    c_stat_p = Any
    c_statvfs_p = Any
    c_utimbuf_p = Any
    c_timespec_p = Any
else:
    c_stat_p = _types.c_stat_p
    c_statvfs_p = _types.c_statvfs_p
    c_utimbuf_p = _types.c_utimbuf_p
    c_timespec_p = _types.c_timespec_p

setxattr_t = _types.setxattr_t
getxattr_t = _types.getxattr_t
if TYPE_CHECKING:
    fuse_file_info = Any
    fuse_context = Any
else:
    fuse_file_info = _types.fuse_file_info
    fuse_context = _types.fuse_context
fuse_buf_flags = _types.fuse_buf_flags
fuse_buf = _types.fuse_buf

if TYPE_CHECKING:

    class _CTypeStub(ctypes.Structure):
        _fields_: ClassVar[list[Any]]

        def __getattr__(self, name: str) -> Any:
            return None

        def __setattr__(self, name: str, value: Any) -> None:
            return None

    class fuse_config(ctypes.Structure):
        pass

    class fuse_bufvec(ctypes.Structure):
        pass

    class fuse_conn_info(_CTypeStub):
        capable: int
        want: int
        capable_ext: int
        want_ext: int
        _CAPABILITY_BITS: ClassVar[dict[FuseCapability, int]]
        _HAS_WANT_EXT: ClassVar[bool]
        _fuse_session_pointer: Any

        def is_capable(self, capability: FuseCapability) -> bool:
            raise NotImplementedError

        def enable_capability(self, capability: FuseCapability) -> bool:
            raise NotImplementedError

        def disable_capability(self, capability: FuseCapability) -> None:
            raise NotImplementedError

    fuse_fi_p = ctypes._Pointer[fuse_file_info]  # noqa: W212
    fuse_bufvec_p = ctypes._Pointer[fuse_bufvec]  # noqa: W212
    fuse_bufvec_pp = ctypes._Pointer[fuse_bufvec_p]  # noqa: W212
    FuseConfigPointer = ctypes._Pointer[fuse_config]  # noqa: W212
    FuseConnInfoPointer = ctypes._Pointer[fuse_conn_info]  # noqa: W212
else:
    fuse_bufvec = _types.fuse_bufvec
    fuse_config = _types.fuse_config
    fuse_conn_info = _types.fuse_conn_info

    fuse_fi_p = ctypes.POINTER(fuse_file_info)
    fuse_bufvec_p = ctypes.POINTER(fuse_bufvec)
    fuse_bufvec_pp = ctypes.POINTER(fuse_bufvec_p)
    FuseConfigPointer = ctypes.POINTER(fuse_config)
    FuseConnInfoPointer = ctypes.POINTER(fuse_conn_info)

fuse_pollhandle_p = _types.fuse_pollhandle_p
fuse_operations = _types.fuse_operations
_CAPABILITY_BITS = _types._CAPABILITY_BITS
_HAS_WANT_EXT = _types._HAS_WANT_EXT
if _system == 'Windows' or _system.startswith('CYGWIN'):
    c_win_long = _types.c_win_long
    c_win_ulong = _types.c_win_ulong
if fuse_version_major == 3:
    fuse_fill_dir_flags = _types.fuse_fill_dir_flags
    fuse_fill_dir_t = _types.fuse_fill_dir_t
    fuse_readdir_flags = _types.fuse_readdir_flags


# Some platforms, like macOS 15, define ENOATTR and ENODATA with different values.
# For missing xattrs, errno is set to the ENOATTR value (e.g. in getxattr and removexattr).
# But, on some other platforms, ENOATTR is missing; use the same value as ENODATA there.
# We have a test that makes sure this is not None for all platforms we test on.
ENOATTR = getattr(errno, 'ENOATTR', getattr(errno, 'ENODATA', None))


# POSIX ACLs are exchanged with the Linux kernel as extended attributes with these keys:
# https://github.com/torvalds/linux/blob/v7.2/include/uapi/linux/xattr.h#L91
XATTR_NAME_POSIX_ACL_ACCESS = 'system.posix_acl_access'
XATTR_NAME_POSIX_ACL_DEFAULT = 'system.posix_acl_default'

# https://github.com/torvalds/linux/blob/v7.2/include/uapi/linux/posix_acl_xattr.h
POSIX_ACL_XATTR_VERSION = 0x0002
# Qualifier of PosixACLEntry for tags that do not have one, defined as -1 in the kernel but converted to uint32_t.
ACL_UNDEFINED_ID = 0xFFFF_FFFF


# https://github.com/torvalds/linux/blob/v7.2/include/uapi/linux/posix_acl.h
class ACLTag(enum.Enum):
    'What the permissions of an ACL entry applies to.'

    # fmt: off
    USER_OBJ  = 0x01   # The usual non-ACL owning user
    USER      = 0x02
    GROUP_OBJ = 0x04   # The usual non-ACL owning group
    GROUP     = 0x08
    MASK      = 0x10
    OTHER     = 0x20
    # fmt: on


class ACLPermission(enum.IntFlag):
    'Permissions of an ACL entry, a combination of READ, WRITE, and EXECUTE.'

    # fmt: off
    READ    = 0x04
    WRITE   = 0x02
    EXECUTE = 0x01
    # fmt: on


class PosixACLEntry(NamedTuple):
    tag: ACLTag
    permissions: ACLPermission
    qualifier: int = ACL_UNDEFINED_ID  # uid for ACLTag.USER, gid for ACLTag.GROUP, else undefined


# struct posix_acl_xattr_header { __le32 a_version; }
_POSIX_ACL_XATTR_HEADER = struct.Struct('<I')
# struct posix_acl_xattr_entry { __le16 e_tag; __le16 e_perm; __le32 e_id; }
_POSIX_ACL_XATTR_ENTRY = struct.Struct('<HHI')


def posix_acl_to_xattr(entries: Iterable[PosixACLEntry]) -> bytes:
    'Pack (tag, permissions, qualifier) triples into the Linux-specific system.posix_acl_access binary format.'

    # Only Linux implements POSIX ACLs as extended file attributes.
    # FreeBSD's fusefs marks FUSE_POSIX_ACL as "not yet implemented":
    #   https://github.com/freebsd/freebsd-src/blob/release/15.1.0/sys/fs/fuse/fuse_internal.c#L1104-L1119
    # macOS uses NFSv4 ACLs and macFUSE does not define the capability at all:
    #   https://github.com/macfuse/library/blob/master/include/fuse_common.h
    if _system != 'Linux':
        raise NotImplementedError(f"POSIX ACLs not (yet) supported for {_system}.")

    # https://github.com/torvalds/linux/blob/v7.2/fs/posix_acl.c#L840-L876
    # The entries are sorted into the canonical order required by the kernel's posix_acl_valid() in
    # https://github.com/torvalds/linux/blob/v7.2/fs/posix_acl.c#L243 via a state machine.
    # The order is: USER_OBJ -> USER -> GROUP_OBJ -> GROUP -> MASK -> OTHER (the same order as their enum values)
    # Multiple named entries with the same tag are additionally sorted by their qualifier.
    # See https://man7.org/linux/man-pages/man5/acl.5.html#VALID_ACLs
    ordered = sorted(entries, key=lambda entry: (entry.tag.value, entry.qualifier))

    packed = []
    for entry in ordered:
        permissions = int(entry.permissions)
        # https://github.com/torvalds/linux/blob/8d3ae59288f1e7d58d76558a6ee96d533bc5019f/fs/posix_acl.c#L250
        # As usual, limited to three permission bits: ACL_READ|ACL_WRITE|ACL_EXECUTE
        if not 0 <= permissions <= 7:
            raise ValueError(f"POSIX ACL entry for {entry.tag.name} has invalid permission bits: {permissions:#x}!")

        if entry.tag in (ACLTag.USER, ACLTag.GROUP):
            if not 0 <= entry.qualifier < ACL_UNDEFINED_ID:
                raise ValueError(
                    f"POSIX ACL entry for {entry.tag.name} requires a defined uid/gid, got {entry.qualifier}!"
                )
            qualifier = entry.qualifier
        else:
            # According to man acl:
            # > Entries with tag types other than ACL_USER or ACL_GROUP have no defined qualifiers.
            if entry.qualifier not in (-1, ACL_UNDEFINED_ID):
                raise ValueError(f"POSIX ACL entry for {entry.tag.name} must not have qualifier {entry.qualifier}!")
            qualifier = ACL_UNDEFINED_ID

        packed.append(_POSIX_ACL_XATTR_ENTRY.pack(entry.tag.value, permissions, qualifier))

    return _POSIX_ACL_XATTR_HEADER.pack(POSIX_ACL_XATTR_VERSION) + b''.join(packed)


def posix_acl_from_xattr(value: bytes) -> list[PosixACLEntry]:
    'Parses the Linux-specific xattr ACL binary format. The inverse of posix_acl_to_xattr.'

    if _system != 'Linux':
        raise NotImplementedError(f"POSIX ACLs not (yet) supported for {_system}.")

    header_size = _POSIX_ACL_XATTR_HEADER.size
    entry_size = _POSIX_ACL_XATTR_ENTRY.size
    if len(value) < header_size or (len(value) - header_size) % entry_size != 0:
        raise ValueError(f"POSIX ACL of size {len(value)} is truncated or contains trailing bytes!")

    version = _POSIX_ACL_XATTR_HEADER.unpack_from(value)[0]
    if version != POSIX_ACL_XATTR_VERSION:
        raise ValueError(f"Expected POSIX ACL version {POSIX_ACL_XATTR_VERSION} but got: {version}!")

    entries = []
    for raw_tag, permissions, qualifier in (
        _POSIX_ACL_XATTR_ENTRY.unpack_from(value, offset) for offset in range(header_size, len(value), entry_size)
    ):
        if not 0 <= permissions <= 7:
            raise ValueError(f"POSIX ACL entry with tag {raw_tag:#x} has invalid permission bits: {permissions:#x}!")

        try:
            tag = ACLTag(raw_tag)
        except ValueError as exception:
            raise ValueError(f"Unknown POSIX ACL tag: {raw_tag:#x}!") from exception
        if tag in (ACLTag.USER, ACLTag.GROUP) and qualifier == ACL_UNDEFINED_ID:
            raise ValueError(f"POSIX ACL entry for {tag.name} requires a defined uid/gid but got ACL_UNDEFINED_ID!")

        entries.append(PosixACLEntry(tag, ACLPermission(permissions), qualifier))
    return entries


if _system == "OpenBSD":

    def fuse_main_real(argc, argv, fuse_ops_v, sizeof_fuse_ops, ctx_p):
        return _libfuse.fuse_main(argc, argv, fuse_ops_v, ctx_p)

elif _librefuse:
    # librefuse's fuse_main_real is only a shim for binaries built against FUSE 2.6: it always interprets
    # the operations as struct fuse_operations_v26. __fuse_main takes the layout version instead of the size.
    # The FUSE 3 fuse_operations defined above is struct fuse_operations_v38 (used for FUSE_USE_VERSION 38..310).
    _REFUSE_OP_VERSION = 38
    # Look it up at import time: without it, falling back to the fuse_main_real shim would crash.
    _refuse_fuse_main = getattr(_libfuse, '__fuse_main')  # noqa: B009

    def fuse_main_real(argc, argv, fuse_ops_v, sizeof_fuse_ops, ctx_p):
        return _refuse_fuse_main(argc, argv, fuse_ops_v, _REFUSE_OP_VERSION, ctx_p)

else:
    fuse_main_real = _libfuse.fuse_main_real


def time_of_timespec(ts, use_ns: bool = False) -> float:
    if use_ns:
        return ts.tv_sec * 10**9 + ts.tv_nsec
    return ts.tv_sec + ts.tv_nsec / 1e9


def set_st_attrs(st, attrs: dict[str, Any], use_ns: bool = False) -> None:
    for key, val in attrs.items():
        if key in ('st_atime', 'st_mtime', 'st_ctime', 'st_birthtime'):
            timespec = getattr(st, key + 'spec', None)
            if timespec is None:
                continue

            if use_ns:
                timespec.tv_sec, timespec.tv_nsec = divmod(int(val), 10**9)
            else:
                timespec.tv_sec = int(val)
                timespec.tv_nsec = int((val - timespec.tv_sec) * 1e9)
        elif getattr(st, key, None) is not None:
            setattr(st, key, val)


def fuse_get_context() -> tuple[int, int, int]:
    'Returns a (uid, gid, pid) tuple'

    ctxp = _libfuse.fuse_get_context()
    ctx = ctxp.contents
    return ctx.uid, ctx.gid, ctx.pid


def fuse_exit() -> None:
    '''
    This will shutdown the FUSE mount and cause the call to FUSE(...) to
    return, similar to sending SIGINT to the process.

    Flags the native FUSE session as terminated and will cause any running FUSE
    event loops to exit on the next opportunity. (see fuse.c::fuse_exit)
    '''
    # OpenBSD doesn't have fuse_exit
    # instead fuse_loop() gracefully catches SIGTERM
    if _system == "OpenBSD":
        os.kill(os.getpid(), SIGTERM)
        return

    fuse_ptr = ctypes.c_void_p(_libfuse.fuse_get_context().contents.fuse)
    _libfuse.fuse_exit(fuse_ptr)


class FuseOSError(OSError):
    def __init__(self, errno):  # noqa: B042
        super().__init__(errno, os.strerror(errno))


# See fuse_lib_opts in fuse.c
_LIBFUSE_2_OPTIONS_REMOVED_IN_FUSE_3 = {"-h", "--help"}
_LIBFUSE_2_OPTIONS_MOVED_INTO_FUSE_3_CONFIG = {
    "hard_remove",
    "use_ino",
    "readdir_ino",
    "direct_io",
    "nopath",
    "intr",
    "intr_signal",
}
_LIBFUSE_3_ONLY_OPTIONS = {"no_rofd_flush", "fmask", "dmask", "parallel_direct_write"}


class FUSE:
    '''
    This class is the lower level interface and should not be subclassed under
    normal use. Its methods are called by fuse.

    Assumes API version 2.6 or later.
    '''

    OPTIONS = (
        ('foreground', '-f'),
        ('debug', '-d'),
        ('nothreads', '-s'),
    )

    def __init__(
        self,
        operations,
        mountpoint: str,
        raw_fi: bool = False,
        encoding: str = 'utf-8',
        errors: str = 'surrogateescape',
        **kwargs,
    ) -> None:
        '''
        Setting raw_fi to True will cause FUSE to pass the fuse_file_info
        class as is to Operations, instead of just the fh field.

        This gives you access to direct_io, keep_cache, etc.
        '''

        self.operations = operations
        self.raw_fi = raw_fi
        self.encoding = encoding
        self.errors = errors
        # Store exception raised during Operations.init because those are critical and should call fuse_exit.
        # Introduced in 2018-03-11. A more descriptive name might be: __critical_init_exception.
        self.__critical_exception: Optional[BaseException] = None

        self.use_ns = getattr(self.operations, 'use_ns', False)
        if not self.use_ns:
            warnings.warn(
                'Time as floating point seconds for utimens is deprecated!\n'
                'To enable time as nanoseconds set the property "use_ns" to '
                'True in your operations class or set your fusepy requirements to <4.',
                DeprecationWarning,
                stacklevel=2,
            )

        if callable(self.operations):
            warnings.warn(
                "The call operator on the Operations object is ignored since mfusepy 3.0!"
                "Use decorators to wrap methods or if really necessary overwrite __getattribute__ instead.",
                DeprecationWarning,
                stacklevel=2,
            )

        args = ['fuse']

        args.extend(flag for arg, flag in self.OPTIONS if kwargs.pop(arg, False))

        kwargs.setdefault('fsname', self.operations.__class__.__name__)
        args.extend(('-o', ','.join(self._normalize_fuse_options(**kwargs)), mountpoint))
        self._libfuse2_options_moved_into_libfuse3_config = {
            key: value for key, value in kwargs.items() if key in _LIBFUSE_2_OPTIONS_MOVED_INTO_FUSE_3_CONFIG
        }

        argsb = [arg.encode(encoding, self.errors) for arg in args]
        argv = (ctypes.c_char_p * len(argsb))(*argsb)

        alternative_callbacks = {
            "readdir": ["readdir_with_offset"],
        }

        # Iterate over all libfuse operations struct methods and check for user-implemented ones in self.operations.
        fuse_ops = fuse_operations()
        callbacks_to_always_add = {'init'}
        for field in fuse_operations._fields_:
            name, prototype = field[:2]
            is_function = hasattr(prototype, 'argtypes')

            check_name = name

            # ftruncate()/fgetattr() are implemented in terms of their
            # non-f-prefixed versions in the operations object
            if check_name in ["ftruncate", "fgetattr"]:
                check_name = check_name[1:]

            value = getattr(self.operations, check_name, None)
            if value is None or getattr(value, 'libfuse_ignore', False):
                skip = check_name not in callbacks_to_always_add
                if skip and check_name in alternative_callbacks:
                    for alternative_name in alternative_callbacks[check_name]:
                        value = getattr(self.operations, alternative_name, None)
                        skip = value is None or getattr(value, 'libfuse_ignore', False)
                        if not skip:
                            break
                if skip:
                    log.debug("Leave libFUSE %s for '%s' uninitialized.", 'callback' if is_function else 'value', name)
                    continue

            # Wrap functions into try-except statements.
            if is_function:
                method: Optional[Any] = None
                if fuse_version_major == 2:
                    method = getattr(self, name + '_fuse_2', None)
                elif fuse_version_major == 3:
                    method = getattr(self, name + '_fuse_3', None)

                if method is not None and hasattr(self, name):
                    raise RuntimeError(
                        "Internal Error: Only either suffixed or non-suffixed methods must exist!"
                        f"Found both for {name!r}."
                    )

                if method is None:
                    method = getattr(self, name, None)
                    if method is None:
                        raise RuntimeError(f"Internal Error: Method wrapper for FUSE callback {name!r} is missing!")

                log.debug("Set libFUSE callback for '%s' to wrapped %s wrapping %s", name, method, value)
                value = prototype(functools.partial(self._wrapper, name, method))
            else:
                log.debug("Set libFUSE value for '%s' to %s", name, value)

            setattr(fuse_ops, name, value)

        try:
            old_handler = signal(SIGINT, SIG_DFL)
        except ValueError:
            old_handler = SIG_DFL

        err = fuse_main_real(len(argsb), argv, ctypes.pointer(fuse_ops), ctypes.sizeof(fuse_ops), None)

        try:
            signal(SIGINT, old_handler)
        except ValueError:
            pass

        del self.operations  # Invoke the destructor
        if self.__critical_exception is not None:
            raise self.__critical_exception
        if err:
            raise RuntimeError(err)

    @staticmethod
    def _normalize_fuse_options(**kargs):
        for key, value in kargs.items():
            if fuse_version_major == 2:
                if key in _LIBFUSE_3_ONLY_OPTIONS:
                    log.warning("Ignore libfuse3-only option: %s (%s)", key, value)
                    continue
            elif fuse_version_major == 3:
                if key in _LIBFUSE_2_OPTIONS_REMOVED_IN_FUSE_3:
                    log.warning("Ignore libfuse2-only option: %s (%s)", key, value)
                    continue
                if key in _LIBFUSE_2_OPTIONS_MOVED_INTO_FUSE_3_CONFIG:
                    continue

            if isinstance(value, bool):
                if value is True:
                    yield key
            else:
                yield f'{key}={value}'

    def _wrapper(self, callback_name: str, func, *args, **kwargs):
        'Decorator for the methods that follow'

        # Catch exceptions from the file system generically so that the whole file system is not torn
        # down by a single fusepy user error. 'init' is special: its return value is only stored as the
        # private_data field of struct fuse_context, so a failure cannot be signaled through the return
        # code. Re-raise it so that FUSE.__init__ aborts instead of continuing with a half-initialized
        # file system.
        try:
            try:
                return func(*args, **kwargs) or 0

            except OSError as e:
                if callback_name == "init":
                    raise
                if isinstance(e.errno, int) and e.errno > 0:
                    is_valid_exception = (callback_name in ("getattr", "fgetattr") and e.errno == errno.ENOENT) or (
                        callback_name == "getxattr" and e.errno == ENOATTR
                    )

                    error_string = ""
                    with contextlib.suppress(ValueError):
                        error_string = os.strerror(e.errno)

                    log.debug(
                        "FUSE operation %s (%s) raised a %s, returning errno %s (%s).",
                        callback_name,
                        args,
                        type(e),
                        e.errno,
                        error_string,
                        exc_info=not is_valid_exception,
                    )
                    return -e.errno
                log.exception(
                    "FUSE operation %s raised an OSError with negative errno %s, returning errno.EINVAL.",
                    callback_name,
                    e.errno,
                )
                return -errno.EINVAL

            except Exception:
                if callback_name == "init":
                    raise
                log.exception("Uncaught exception from FUSE operation %s, returning errno.EINVAL.", callback_name)
                return -errno.EINVAL

        except BaseException as e:  # noqa: B036
            # Do not overwrite the first exception with e.g. the exception from fuse_operations.destroy,
            # which is still called, even if init raises. Other callback methods are not called during init.
            #
            # FUSE.__init__
            # -> fuse_main_real
            # |  -> fuse_operations.init
            # |     -> FUSE._wrapper
            # |        -> FUSE.init_fuse_2/3
            # |        |  -> FUSE._init
            # |        |     -> Operations.init
            # |        |        ! may raise an exception that FUSE._wrapper catches
            # |        -> self.__critical_exception = ...
            # |        -> fuse_exit()
            # |           -> fuse_operations.destroy
            # |              -> FUSE._wrapper
            # |                 -> FUSE.destroy
            # |                    -> Operations.destroy
            # |                       ! can raise again and overwrite self.__critical_exception
            # -> FUSE.__init__ raises the stored exception
            if self.__critical_exception is None:
                self.__critical_exception = e

            log.critical(
                "Uncaught critical exception from FUSE operation %s, aborting.",
                callback_name,
                exc_info=True,
            )
            # the raised exception (even SystemExit) will be caught by FUSE
            # potentially causing SIGSEGV, so tell system to stop/interrupt FUSE
            fuse_exit()
            # The init callback returns void *, so a negative errno would become a bogus non-NULL private_data.
            return 0 if callback_name == "init" else -errno.EFAULT

    def getattr_fuse_2(self, path: bytes, buf: c_stat_p):
        return self.fgetattr(path, buf, None)

    def getattr_fuse_3(self, path: bytes, buf: c_stat_p, fip: fuse_fi_p):
        return self.fgetattr(path, buf, fip)

    def readlink(self, path: bytes, buf: c_byte_p, bufsize: int) -> int:
        ret = self.operations.readlink(path.decode(self.encoding, self.errors)).encode(self.encoding, self.errors)

        # copies a string into the given buffer
        # (null terminated and truncated if necessary)
        data = ctypes.create_string_buffer(ret[: bufsize - 1])
        ctypes.memmove(buf, data, len(data))
        return 0

    def mknod(self, path: bytes, mode: int, dev: int) -> int:
        return self.operations.mknod(path.decode(self.encoding, self.errors), mode, dev)

    def mkdir(self, path: bytes, mode: int) -> int:
        return self.operations.mkdir(path.decode(self.encoding, self.errors), mode)

    def unlink(self, path: bytes) -> int:
        return self.operations.unlink(path.decode(self.encoding, self.errors))

    def rmdir(self, path: bytes) -> int:
        return self.operations.rmdir(path.decode(self.encoding, self.errors))

    def symlink(self, source: bytes, target: bytes) -> int:
        'creates a symlink `target -> source` (e.g. ln -s source target)'

        return self.operations.symlink(
            target.decode(self.encoding, self.errors), source.decode(self.encoding, self.errors)
        )

    def rename_fuse_2(self, old: bytes, new: bytes) -> int:
        return self.operations.rename(old.decode(self.encoding, self.errors), new.decode(self.encoding, self.errors))

    def rename_fuse_3(self, old: bytes, new: bytes, flags: int) -> int:
        return self.rename_fuse_2(old, new)

    def link(self, source: bytes, target: bytes):
        'creates a hard link `target -> source` (e.g. ln source target)'

        return self.operations.link(
            target.decode(self.encoding, self.errors), source.decode(self.encoding, self.errors)
        )

    def chmod_fuse_2(self, path: Optional[bytes], mode: int) -> int:
        return self.operations.chmod(None if path is None else path.decode(self.encoding, self.errors), mode)

    def chmod_fuse_3(self, path: Optional[bytes], mode: int, fip: fuse_fi_p) -> int:
        return self.operations.chmod(None if path is None else path.decode(self.encoding, self.errors), mode)

    def _chown(self, path: Optional[bytes], uid: int, gid: int) -> int:
        # Check if any of the arguments is a -1 that has overflowed
        if c_uid_t(uid + 1).value == 0:
            uid = -1
        if c_gid_t(gid + 1).value == 0:
            gid = -1

        return self.operations.chown(None if path is None else path.decode(self.encoding, self.errors), uid, gid)

    def chown_fuse_2(self, path: Optional[bytes], uid: int, gid: int) -> int:
        return self._chown(path, uid, gid)

    def chown_fuse_3(self, path: Optional[bytes], uid: int, gid: int, fip: fuse_fi_p) -> int:
        return self._chown(path, uid, gid)

    def truncate_fuse_2(self, path: Optional[bytes], length: int) -> int:
        return self.operations.truncate(None if path is None else path.decode(self.encoding, self.errors), length)

    def truncate_fuse_3(self, path: Optional[bytes], length: int, fip: fuse_fi_p) -> int:
        return self.operations.truncate(None if path is None else path.decode(self.encoding, self.errors), length)

    def open(self, path: bytes, fip) -> int:
        fi = fip.contents
        if self.raw_fi:
            return self.operations.open(path.decode(self.encoding, self.errors), fi)
        fi.fh = self.operations.open(path.decode(self.encoding, self.errors), fi.flags)
        return 0

    def read(self, path: Optional[bytes], buf, size: int, offset: int, fip: fuse_fi_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        ret = self.operations.read(None if path is None else path.decode(self.encoding, self.errors), size, offset, fh)

        if not ret:
            return 0

        retsize = len(ret)
        if retsize > size:
            raise FuseOSError(errno.EIO)

        ctypes.memmove(buf, ret, retsize)
        return retsize

    def write(self, path: Optional[bytes], buf: c_byte_p, size: int, offset: int, fip: fuse_fi_p) -> int:
        data = ctypes.string_at(buf, size)
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.write(
            None if path is None else path.decode(self.encoding, self.errors), data, offset, fh
        )

    def statfs(self, path: bytes, buf: c_statvfs_p) -> int:
        stv = buf.contents
        attrs = self.operations.statfs(path.decode(self.encoding, self.errors))
        for key, val in attrs.items():
            if hasattr(stv, key):
                setattr(stv, key, val)

        return 0

    def flush(self, path: Optional[bytes], fip: fuse_fi_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.flush(None if path is None else path.decode(self.encoding, self.errors), fh)

    def release(self, path: Optional[bytes], fip: fuse_fi_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.release(None if path is None else path.decode(self.encoding, self.errors), fh)

    def fsync(self, path: Optional[bytes], datasync: int, fip: fuse_fi_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.fsync(None if path is None else path.decode(self.encoding, self.errors), datasync, fh)

    def syncfs(self, path: bytes) -> int:
        return self.operations.syncfs(path.decode(self.encoding, self.errors))

    def setxattr(self, path: bytes, name: bytes, value: c_byte_p, size: int, options: int, *args) -> int:
        return self.operations.setxattr(
            path.decode(self.encoding, self.errors),
            name.decode(self.encoding, self.errors),
            ctypes.string_at(value, size),
            options,
            *args,
        )

    def getxattr(self, path: bytes, name: bytes, value: c_byte_p, size: int, *args) -> int:
        ret = self.operations.getxattr(
            path.decode(self.encoding, self.errors), name.decode(self.encoding, self.errors), *args
        )

        retsize = len(ret)
        # allow size queries
        if not value:
            return retsize

        # do not truncate
        if retsize > size:
            return -errno.ERANGE

        # Does not add trailing 0
        buf = ctypes.create_string_buffer(ret, retsize)
        ctypes.memmove(value, buf, retsize)

        return retsize

    def listxattr(self, path: bytes, namebuf: c_byte_p, size: int) -> int:
        attrs = self.operations.listxattr(path.decode(self.encoding, self.errors)) or ''
        ret = '\x00'.join(attrs).encode(self.encoding, self.errors)
        if len(ret) > 0:
            ret += '\x00'.encode(self.encoding, self.errors)

        retsize = len(ret)
        # allow size queries
        if not namebuf:
            return retsize

        # do not truncate
        if retsize > size:
            return -errno.ERANGE

        buf = ctypes.create_string_buffer(ret, retsize)
        ctypes.memmove(namebuf, buf, retsize)

        return retsize

    def removexattr(self, path: bytes, name: bytes) -> int:
        return self.operations.removexattr(
            path.decode(self.encoding, self.errors), name.decode(self.encoding, self.errors)
        )

    def opendir(self, path: bytes, fip: fuse_fi_p) -> int:
        # Ignore raw_fi
        fip.contents.fh = self.operations.opendir(path.decode(self.encoding, self.errors))
        return 0

    # == About readdir and what should be returned ==
    #
    # Study the implementation in 2.9.9 in fuse.c
    # https://github.com/libfuse/libfuse/blob/fuse_2_9_bugfix/lib/fuse.c
    # Libfuse is split in a high-level and low-level API. We use the former, which calls the latter.
    # The call chain:
    #
    #  1. The fuse_lowlevel_ops.readdir callback is initialized with fuse_lib_readdir.
    #     This still gets an inode as argument from the low-level interface.
    #  2. readdir_fill: If the high-level API callback fuse_operations.readdir is set, then the inode is
    #     converted to a path via get_path -> get_path_common -> try_get_path -> get_node -> get_node_nocheck,
    #     which looks up f->id_table.array[hashid_hash(f, nodeid)], so yeah, basically a std::unorderd_map,
    #     and calls fuse_fs_readdir with the path.
    #  3. fuse_fs_readdir: calls the readdir callback if set, or the getdir callback with a "filler" callback.
    #  4. The filler callback is specified in readdir_fill and is simply fill_dir
    #  5. fill_dir copies the full struct stat argument if given and calls fuse_add_direntry_to_dh with it.
    #  6. fuse_lowlevel.c:fuse_add_direntry_to_dh mallocs a new fuse_direntry, strdups the name and copies the
    #     full stat object and appends it to the fuse_dh linked list!
    #
    # If offset != 0:
    #  6. fuse.c:fill_dir checks whether the fuse_dh is filled and returns 1 if so.
    #     May increase its size in extend_contents.
    #  7. Calls fuse_lowlevel.c:fuse_add_direntry with offset argument
    #  8. fuse_lowlevel.c:fuse_add_direntry -> fuse_add_dirent
    #  9. fuse_add_dirent basically only copies the inode and the mode!!! NOTHING ELSE:
    #             struct fuse_dirent *dirent = (struct fuse_dirent *) buf;
    #       dirent->ino = stbuf->st_ino;
    #       dirent->off = off;
    #       dirent->namelen = namelen;
    #       dirent->type = (stbuf->st_mode & 0170000) >> 12;
    #       strncpy(dirent->name, name, namelen);
    #     Everything we do to fill the whole stat struct is for naught!
    #     ONLY "stbuf->st_mode & 0170000" IS USED. ONLY 4 BITS.
    #     https://github.com/torvalds/linux/blob/1934261d897467a924e2afd1181a74c1cbfa2c1d/include/uapi/linux/stat.h#L9
    #         #define S_IFMT  00170000
    #         #define S_IFSOCK 0140000
    #         #define S_IFLNK  0120000
    #         #define S_IFREG  0100000
    #         #define S_IFBLK  0060000
    #         #define S_IFDIR  0040000
    #         #define S_IFCHR  0020000
    #         #define S_IFIFO  0010000
    #         #define S_ISUID  0004000
    #         #define S_ISGID  0002000
    #         #define S_ISVTX  0001000
    #      -> I'm not sure whether all of these are actually required. It may also be that file and directory
    #         would suffice.
    #
    # The important thing to know here is that fuse_dirent, the struct defined by the Linux Kernel FUSE API:
    #     https://github.com/torvalds/linux/blob/1934261d897467a924e2afd1181a7/include/uapi/linux/fuse.h#L1005-L1010
    #     https://man7.org/linux/man-pages/man4/fuse.4.html
    # Only has members for ino, off, nameln, type, and name. Everything else is cruft added by the libfuse
    # abstraction layer.
    #
    # This changes a bit with FUSE 3, which also adds support for readdir_plus. However, when talking about
    # FUSE 3, we are only talking about a major version change in libfuse, not the Kernel FUSE API, I think.
    #
    # Steps 1-4 are the same as in FUSE 2.9
    # Step 4: The filler callback can be chosen via the new flags argument to readdir:
    #         fuse_fill_dir_t filler = (flags & FUSE_READDIR_PLUS) ? fill_dir_plus : fill_dir;
    # Steps 5-7 are still the same when the FUSE_READDIR_PLUS flag is not set, which is the default!
    # If it is set, then the fill_dir_plus filler callback calls fuse_add_direntry_plus instead of
    # fuse_add_direntry.
    # fuse_add_direntry_plus converts the stat struct in the fuse_attr attr member of the
    # fuse_entry_out entry_out in the fuse_direntplus struct. fuse_attr has 16 members.
    # https://github.com/torvalds/linux/blob/1934261d897467a924e2afd1181a7/include/uapi/linux/fuse.h#L263C1-L280C3
    def _readdir(self, path: Optional[bytes], buf, filler, offset: int, fip: fuse_fi_p) -> int:
        # Ignore raw_fi
        # ctypes struct fields are assigned outside __init__ by design.
        # pylint: disable=attribute-defined-outside-init
        st = c_stat()

        decoded_path = None if path is None else path.decode(self.encoding, self.errors)
        use_readdir_with_offset = hasattr(self.operations, "readdir_with_offset") and not getattr(
            self.operations.readdir_with_offset, "libfuse_ignore", False
        )
        if _system == 'OpenBSD' and getattr(getattr(self.operations, "readdir", None), "libfuse_ignore", False):
            # OpenBSD (FUSE 2.6) does not support readdir_with_offset with arbitrary offsets.
            # It seems to call readdir_with_offset with offsets like 0, 4096, etc., which is
            # not compatible with our example fs implementations.
            use_readdir_with_offset = False
        items = (
            self.operations.readdir_with_offset(decoded_path, offset, fip.contents.fh)
            if use_readdir_with_offset
            else self.operations.readdir(decoded_path, fip.contents.fh)
        )

        encountered_non_zero_offset = False
        for item in items:
            # Only st_mode and st_ino are forwarded. Reset both here because str, int, and partial dict entries can
            # follow each other, so a per-branch reset would still leave one of them stale.
            st.st_mode = 0
            st.st_ino = 0
            has_stat = False
            if isinstance(item, str):
                has_stat = True
                name = item
                offset = 0
            else:
                name, attrs, offset = item
                if not use_readdir_with_offset and offset != 0:
                    encountered_non_zero_offset = True
                    offset = 0

                if isinstance(attrs, int):
                    st.st_mode = attrs
                    has_stat = True
                elif isinstance(attrs, dict):
                    # Only the mode and ino (if use_ino is True) are used! The caller may skip everything else.
                    # See the members in the fuse_dirent Linux kernel struct. Only those can be used, I think.
                    # https://github.com/torvalds/linux/blob/1934261d897467a924e2a/include/uapi/linux/fuse.h#L1005-L1010
                    for key in ['st_mode', 'st_ino']:
                        if key in attrs:
                            setattr(st, key, attrs[key])
                    has_stat = True

            encoded_name = name.encode(self.encoding, self.errors)
            if fuse_version_major == 2:
                if filler(buf, encoded_name, st if has_stat else None, offset) != 0:  # type: ignore
                    break
            elif fuse_version_major == 3:
                if filler(buf, encoded_name, st if has_stat else None, offset, 0) != 0:
                    break

        if encountered_non_zero_offset and not use_readdir_with_offset:
            log.warning("When returning non-zero offsets from readdir, you should use readdir_with_offset instead.")

        return 0

    def readdir_fuse_2(self, path: Optional[bytes], buf, filler, offset: int, fip: fuse_fi_p) -> int:
        return self._readdir(path, buf, filler, offset, fip)

    def readdir_fuse_3(self, path: Optional[bytes], buf, filler, offset: int, fip: fuse_fi_p, flags: int) -> int:
        # TODO if bit 0 (FUSE_READDIR_PLUS) is set in flags, then we might want to gather more metadata
        #      and return it in "filler" with bit 1 (FUSE_FILL_DIR_PLUS) being set.
        # Ignore raw_fi
        return self._readdir(path, buf, filler, offset, fip)

    def releasedir(self, path: Optional[bytes], fip: fuse_fi_p) -> int:
        # Ignore raw_fi
        return self.operations.releasedir(
            None if path is None else path.decode(self.encoding, self.errors), fip.contents.fh
        )

    def fsyncdir(self, path: Optional[bytes], datasync: int, fip: fuse_fi_p) -> int:
        # Ignore raw_fi
        return self.operations.fsyncdir(
            None if path is None else path.decode(self.encoding, self.errors), datasync, fip.contents.fh
        )

    def _init(self, conn: Optional[FuseConnInfoPointer], config: Optional[FuseConfigPointer]) -> None:
        if hasattr(self.operations, "init_with_config") and not getattr(
            self.operations.init_with_config, "libfuse_ignore", False
        ):
            conn_info = None
            if conn is not None:
                conn_info = conn.contents
                # Mark the real, session-embedded struct so that fuse_conn_info.enable_capability can call
                # libfuse's fuse_set_feature_flag, which needs the enclosing session.
                conn_info._fuse_session_pointer = conn
            self.operations.init_with_config(conn_info, None if config is None else config.contents)
        elif hasattr(self.operations, "init") and not getattr(self.operations.init, "libfuse_ignore", False):
            self.operations.init("/")

    def init_fuse_2(self, conn: Optional[FuseConnInfoPointer]) -> None:
        self._init(conn, None)

    def init_fuse_3(self, conn: Optional[FuseConnInfoPointer], config: FuseConfigPointer) -> None:
        if config:
            if getattr(self.operations, 'flag_nopath', False) and getattr(self.operations, 'flag_nullpath_ok', False):
                config.contents.nullpath_ok = True
            for option, value in self._libfuse2_options_moved_into_libfuse3_config.items():
                config_option = option
                if option == 'nopath':
                    if not value:
                        continue
                    config_option = 'nullpath_ok'
                if not hasattr(config.contents, config_option):
                    raise RuntimeError(f"FUSE 3 cannot set the libfuse 2 option {option!r}")
                setattr(config.contents, config_option, value)
        self._init(conn, config)

    def destroy(self, private_data: c_void_p) -> None:
        return self.operations.destroy('/')

    def access(self, path: bytes, amode: int) -> int:
        return self.operations.access(path.decode(self.encoding, self.errors), amode)

    def create(self, path: bytes, mode: int, fip: fuse_fi_p) -> int:
        fi = fip.contents
        decoded_path = path.decode(self.encoding, self.errors)

        if self.raw_fi:
            return self.operations.create(decoded_path, mode, fi)
        if len(inspect.signature(self.operations.create).parameters) == 2:
            fi.fh = self.operations.create(decoded_path, mode)
        else:
            fi.fh = self.operations.create(decoded_path, mode, fi.flags)
        return 0

    def ftruncate(self, path: Optional[bytes], length: int, fip: fuse_fi_p) -> int:
        fh = (fip.contents if self.raw_fi else fip.contents.fh) if fip else None
        return self.operations.truncate(None if path is None else path.decode(self.encoding, self.errors), length, fh)

    def fgetattr(self, path: Optional[bytes], buf: c_stat_p, fip: Optional[fuse_fi_p]) -> int:
        ctypes.memset(buf, 0, ctypes.sizeof(c_stat))

        st = buf.contents
        fh = (fip.contents if self.raw_fi else fip.contents.fh) if fip else None

        attrs = self.operations.getattr(None if path is None else path.decode(self.encoding, self.errors), fh)
        set_st_attrs(st, attrs, use_ns=self.use_ns)
        return 0

    def lock(self, path: Optional[bytes], fip: fuse_fi_p, cmd: int, lock) -> int:
        fh = (fip.contents if self.raw_fi else fip.contents.fh) if fip else None
        return self.operations.lock(None if path is None else path.decode(self.encoding, self.errors), fh, cmd, lock)

    def utimens_fuse_2(self, path: Optional[bytes], buf: c_timespec_p) -> int:
        if buf:
            atime = time_of_timespec(buf[0], use_ns=self.use_ns)
            mtime = time_of_timespec(buf[1], use_ns=self.use_ns)
            times = (atime, mtime)
        else:
            times = None

        return self.operations.utimens(None if path is None else path.decode(self.encoding, self.errors), times)

    def utimens_fuse_3(self, path: Optional[bytes], buf: c_timespec_p, fip: fuse_fi_p) -> int:
        return self.utimens_fuse_2(path, buf)

    def bmap(self, path: bytes, blocksize: int, idx: c_uint64_p) -> int:
        return self.operations.bmap(path.decode(self.encoding, self.errors), blocksize, idx)

    def ioctl(self, path: Optional[bytes], cmd: int, arg: c_void_p, fip: fuse_fi_p, flags: int, data: c_void_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.ioctl(
            None if path is None else path.decode(self.encoding, self.errors), cmd, arg, fh, flags, data
        )

    def poll(self, path: Optional[bytes], fip: fuse_fi_p, ph, reventsp) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.poll(None if path is None else path.decode(self.encoding, self.errors), fh, ph, reventsp)

    def write_buf(self, path: Optional[bytes], buf: fuse_bufvec_p, offset: int, fip: fuse_fi_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.write_buf(
            None if path is None else path.decode(self.encoding, self.errors), buf, offset, fh
        )

    def read_buf(self, path: Optional[bytes], bufpp: fuse_bufvec_pp, size: int, offset: int, fip: fuse_fi_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.read_buf(
            None if path is None else path.decode(self.encoding, self.errors), bufpp, size, offset, fh
        )

    def flock(self, path: Optional[bytes], fip: fuse_fi_p, op: int) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.flock(None if path is None else path.decode(self.encoding, self.errors), fh, op)

    def fallocate(self, path: Optional[bytes], mode: int, offset: int, size: int, fip: fuse_fi_p) -> int:
        fh = fip.contents if self.raw_fi else fip.contents.fh
        return self.operations.fallocate(
            None if path is None else path.decode(self.encoding, self.errors), mode, offset, size, fh
        )


def _nullable_dummy_function(method):
    '''
    Marks the given method as to be ignored by the 'FUSE' class.
    This makes it possible to add methods with the self-documenting function signatures
    while still not giving any actual callbacks to libfuse as long as these methods are
    not overwritten by a method in a subclassed 'Operations' class.
    '''
    method.libfuse_ignore = True
    return method


class Operations:
    '''
    This class should be subclassed and passed as an argument to FUSE on
    initialization. All operations should raise a FuseOSError exception on
    error.

    When in doubt of what an operation should do, check the FUSE header file
    or the corresponding system call man page.

    Any method that is not overwritten will not be set up for libfuse.
    This has the side effect that libfuse can implement fallbacks in case
    callbacks are not implemented. For example 'read' will be used when 'read_buf'
    is not implemented.

    This has the side effect that trace debug output, enabled with -o debug,
    for these FUSE function will not be printed. To enable the debug output,
    it should be overwritten with a method simply raising FuseOSError(errno.ENOSYS).

    Most function should return 0 on success and -errno.<CODE> on error and,
    if documented, positive numbers as values. Raising OSError(errno.<CODE>)
    also works and has to be used for those methods returning something other
    than int.
    '''

    @_nullable_dummy_function
    def access(self, path: str, amode: int) -> int:
        return 0

    @_nullable_dummy_function
    def bmap(self, path: str, blocksize: int, idx: c_uint64_p) -> int:
        return 0

    @_nullable_dummy_function
    def chmod(self, path: str, mode: int) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def chown(self, path: str, uid: int, gid: int) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def create(self, path: str, mode: int, fi: Optional[Union[fuse_file_info, int]] = None) -> int:
        '''
        When raw_fi is False (default case), create should return a
        numerical file handle and the signature of create becomes:
          create(self, path, mode, flags)

        When raw_fi is True the file handle should be set directly by create
        and return 0.
        '''

        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def destroy(self, path: str) -> None:
        'Called on filesystem destruction. Path is always /'

    @_nullable_dummy_function
    def flush(self, path: str, fh: int) -> int:
        return 0

    @_nullable_dummy_function
    def fsync(self, path: str, datasync: int, fh: int) -> int:
        return 0

    @_nullable_dummy_function
    def fsyncdir(self, path: str, datasync: int, fh: int) -> int:
        return 0

    @_nullable_dummy_function
    def syncfs(self, path: str) -> int:
        return 0

    # Either fgetattr or getattr must be non-null or else libfuse 2.6 will segfault
    # with auto-cache enabled. In FUSE 2.9.9, 3.16, setting this to nullptr, should work fine.
    # https://github.com/libfuse/libfuse/blob/0a0db26bd269562676b6251e8347f4b89907ace3/lib/fuse.c#L1483-L1486
    # That particular location seems to have been fixed in 2.8.0 and 2.7.0, but not in 2.6.5.
    # It seems to have been fixed only by accident in feature commit:
    # https://github.com/libfuse/libfuse/commit/3a7c00ec0c156123c47b53ec1cd7ead001fa4dfb
    def getattr(self, path: str, fh: Optional[int] = None) -> dict[str, Any]:
        '''
        Returns a dictionary with keys identical to the stat C structure of
        stat(2).

        st_atime, st_mtime and st_ctime should be floats.

        NOTE: There is an incompatibility between Linux and Mac OS X
        concerning st_nlink of directories. Mac OS X counts all files inside
        the directory, while Linux counts only the subdirectories.
        '''

        if path != '/':
            raise FuseOSError(errno.ENOENT)
        return {'st_mode': (S_IFDIR | 0o755), 'st_nlink': 2}

    @_nullable_dummy_function
    def init(self, path: str) -> None:
        '''
        Called on filesystem initialization. (Path is always /)

        Use it instead of __init__ if you start threads on initialization.
        '''

    @_nullable_dummy_function
    def init_with_config(self, conn_info: Optional[fuse_conn_info], config_3: Optional[fuse_config]) -> None:
        '''
        Called on filesystem initialization. Same function as 'init' but with more parameters.
        Only either 'init' or 'init_with_config' should be overridden.
        Use it instead of __init__ if you start threads on initialization.
        Argument config_3 should be ignored when a FUSE 2 library is loaded.

        Request optional kernel features that this file system makes use of with
        'conn_info.enable_capability(FuseCapability.WRITEBACK_CACHE)'. It returns False if the loaded
        implementation does not define the capability or the kernel does not support it.
        '''

    @_nullable_dummy_function
    def ioctl(self, path: str, cmd: int, arg: c_void_p, fh: int, flags: int, data: c_void_p) -> int:
        raise FuseOSError(errno.ENOTTY)

    @_nullable_dummy_function
    def link(self, target: str, source: str) -> int:
        'creates a hard link `target -> source` (e.g. ln source target)'

        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def listxattr(self, path: str) -> Iterable[str]:
        '''
        Return all extended file attribute keys for the specified path.
        Should return an iterable of text strings.
        '''
        return []

    @_nullable_dummy_function
    def getxattr(self, path: str, name: str, position: int = 0) -> bytes:
        '''
        Return the extended file attribute value to the specified (key) name and path.
        Should return a bytes object.

        position is only passed on macOS (macFUSE), on all other platforms it is always 0.
        It is the byte offset into the attribute value, as in macOS getxattr(2). macOS only uses it
        for the resource fork attribute (com.apple.ResourceFork), for all other attributes it is 0.
        Most filesystems can ignore it, but overrides must keep the parameter because macFUSE passes it.
        '''
        raise FuseOSError(ENOTSUP)

    @_nullable_dummy_function
    def lock(self, path: str, fh: int, cmd: int, lock) -> int:
        raise FuseOSError(errno.ENOSYS)

    @_nullable_dummy_function
    def mkdir(self, path: str, mode: int) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def mknod(self, path: str, mode: int, dev: int) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def open(self, path: str, flags: int) -> int:
        '''
        When raw_fi is False (default case), open should return a numerical
        file handle.

        When raw_fi is True the signature of open becomes:
            open(self, path, fi)

        and the file handle should be set directly.
        '''

        return 0

    @_nullable_dummy_function
    def opendir(self, path: str) -> int:
        'Returns a numerical file handle.'

        return 0

    @_nullable_dummy_function
    def read(self, path: str, size: int, offset: int, fh: int) -> bytes:
        'Returns bytes containing the requested data.'

        raise FuseOSError(errno.EIO)

    @_nullable_dummy_function
    def readdir(self, path: str, fh: int) -> ReadDirResult:
        '''
        Can return either a list of names, or a list of (name, attrs, offset)
        tuples. attrs is a dict as in getattr.
        Only st_mode in attrs is used! In the future it may be possible to simply return the mode.
        The 'offset' argument should almost always be 0. If you want to support non-zero offsets
        to avoid memory issues for very large directories, implement readdir_with_offset instead!
        '''

        return ['.', '..']

    @_nullable_dummy_function
    def readdir_with_offset(self, path: str, offset: int, fh: int) -> ReadDirResult:
        '''
        Similar to readdir but takes an additional 'offset' argument, which is inaptly named in FUSE
        because it also is known to contain inodes, hashes, pointers to B-Trees and whatever.
        https://unix.stackexchange.com/questions/625899/correctly-implementing-seeking-in-fuse-readdir-operation
        The user implementation should use this information to resume yieldings results for readdir
        at the given offset. Not all of the values yielded by the generator might be used. If some
        are not used, this function will be called again with a different offset.
        '''

        return ['.', '..']

    @_nullable_dummy_function
    def readlink(self, path: str) -> str:
        raise FuseOSError(errno.ENOENT)

    @_nullable_dummy_function
    def release(self, path: str, fh: int) -> int:
        return 0

    @_nullable_dummy_function
    def releasedir(self, path: str, fh: int) -> int:
        return 0

    @_nullable_dummy_function
    def removexattr(self, path: str, name: str) -> int:
        raise FuseOSError(ENOTSUP)

    @_nullable_dummy_function
    def rename(self, old: str, new: str) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def rmdir(self, path: str) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def setxattr(self, path: str, name: str, value: bytes, options: int, position: int = 0) -> int:
        '''
        Set the extended file attribute value for the specified (key) name and path.
        options are the XATTR_CREATE / XATTR_REPLACE flags of setxattr(2).

        position is only passed on macOS (macFUSE), on all other platforms it is always 0.
        It is the byte offset into the attribute value, as in macOS setxattr(2). macOS only uses it
        for the resource fork attribute (com.apple.ResourceFork), for all other attributes it is 0.
        Most filesystems can ignore it, but overrides must keep the parameter because macFUSE passes it.
        '''
        raise FuseOSError(ENOTSUP)

    @_nullable_dummy_function
    def statfs(self, path: str) -> dict[str, int]:
        '''
        Returns a dictionary with keys identical to the statvfs C structure of
        statvfs(3).

        On Mac OS X f_bsize and f_frsize must be a power of 2
        (minimum 512).
        '''

        return {}

    @_nullable_dummy_function
    def symlink(self, target: str, source: str) -> int:
        'creates a symlink `target -> source` (e.g. ln -s source target)'

        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def truncate(self, path: str, length: int, fh: Optional[int] = None) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def unlink(self, path: str) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def utimens(self, path: str, times: Optional[tuple[int, int]] = None) -> int:
        'Times is a (atime, mtime) tuple. If None use current time.'

        return 0

    @_nullable_dummy_function
    def write(self, path: str, data: bytes, offset: int, fh: int) -> int:
        raise FuseOSError(errno.EROFS)

    @_nullable_dummy_function
    def poll(self, path: str, fh: int, ph, reventsp) -> int:
        raise FuseOSError(errno.ENOSYS)

    @_nullable_dummy_function
    def write_buf(self, path: str, buf: fuse_bufvec_p, offset: int, fh: int) -> int:
        raise FuseOSError(errno.ENOSYS)

    @_nullable_dummy_function
    def read_buf(self, path: str, bufpp: fuse_bufvec_pp, size: int, offset: int, fh: int) -> int:
        raise FuseOSError(errno.ENOSYS)

    @_nullable_dummy_function
    def flock(self, path: Optional[str], fh: int, op: int) -> int:
        raise FuseOSError(errno.ENOSYS)

    @_nullable_dummy_function
    def fallocate(self, path: str, mode: int, offset: int, size: int, fh: int) -> int:
        raise FuseOSError(errno.ENOSYS)


callback_logger = logging.getLogger('fuse.log-mixin')


def _log_method_call(method, *args):
    # For methods, 'args' will start with 'self'!
    callback_logger.debug('-> %s %s', method.__name__, repr(args))
    ret = '[Unhandled Exception]'
    try:
        ret = method(*args)
        return ret
    except OSError as e:
        ret = str(e)
        raise
    finally:
        callback_logger.debug('<- %s %s', method.__name__, repr(ret))


class LoggingMixIn:
    """
    This class can be inherited from in addition to Operations to enable logging for all Operation callbacks.
    Using the decorator is to be preferred!
    """

    def __getattribute__(self, name):
        value = super().__getattribute__(name)
        if (
            not name.startswith('_')
            and callable(value)
            and hasattr(Operations, name)
            and not getattr(value, 'libfuse_ignore', False)
        ):
            return functools.partial(_log_method_call, value)
        return value


def log_callback(method):
    """Simple decorator that adds log output for the decorated method."""

    # For some weird reason functools.partial(_wrap_method_call, method) does not work?!
    def wrap_method_call(*args):
        return _log_method_call(method, *args)

    return wrap_method_call


def overrides(parent_class):
    """Simple decorator that checks that a method with the same name exists in the parent class"""
    # I tried typing.override (Python 3.12+), but support for it does not seem to be ideal (yet)
    # and portability also is an issue. https://github.com/google/pytype/issues/1915 Maybe in 3 years.

    def overrider(method):
        if platform.python_implementation() == 'PyPy':
            return method

        assert method.__name__ in dir(parent_class)
        parent_method = getattr(parent_class, method.__name__)
        assert callable(parent_method)

        if os.getenv('MFUSEPY_CHECK_OVERRIDES', '').lower() not in ('1', 'yes', 'on', 'enable', 'enabled'):
            return method

        # Example return of get_type_hints:
        # {'path': <class 'str'>,
        #  'return': typing.Union[typing.Iterable[str], typing.Dict[str, bytes, NoneType]}
        parent_types = get_type_hints(parent_method)
        # If the parent is not typed, e.g., fusepy, then do not show errors for the typed derived class.
        for argument, argument_type in get_type_hints(method).items():
            if argument in parent_types:
                parent_type = parent_types[argument]
                assert argument_type == parent_type, f"{method.__name__}: {argument}: {argument_type} != {parent_type}"

        return method

    return overrider


__all__: list[str] = [  # noqa: RUF022 - Grouped by purpose, not alphabetically.
    # Core API
    'FUSE',
    'Operations',
    'FuseOSError',
    'LoggingMixIn',
    'ReadDirResult',
    # Decorators, logging, and context helpers
    'overrides',
    'log_callback',
    'callback_logger',
    'fuse_get_context',
    'fuse_exit',
    'fuse_main_real',
    # Version and common constants
    'fuse_version_major',
    'fuse_version_minor',
    'get_fuse_version',
    'ENOATTR',
    'ENOTSUP',
    # Capabilities
    'FuseCapability',
    # Callback type hints: TODO: These are too system-dependant and should have been a dict.
    'fuse_file_info',
    'fuse_conn_info',
    'fuse_config',
    'fuse_bufvec_p',
    'fuse_bufvec_pp',
    # POSIX ACL helpers
    'ACLPermission',
    'ACLTag',
    'PosixACLEntry',
    'ACL_UNDEFINED_ID',
    'POSIX_ACL_XATTR_VERSION',
    'XATTR_NAME_POSIX_ACL_ACCESS',
    'XATTR_NAME_POSIX_ACL_DEFAULT',
    'posix_acl_to_xattr',
    'posix_acl_from_xattr',
]

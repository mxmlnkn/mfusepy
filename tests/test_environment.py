#!/usr/bin/env python3
# pylint: disable=protected-access,wrong-import-position

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import mfusepy  # noqa: E402


def _mock_runtime(monkeypatch, libraries, versions, system='Linux'):
    requested = []

    def fake_find_library(name):
        requested.append(name)
        return libraries.get(name)

    def fake_cdll(path):
        return SimpleNamespace(_name=path)

    def fake_get_fuse_version(libfuse):
        return versions[libfuse._name][:2]

    def fake_get_fuse_version_patch(libfuse):
        return versions[libfuse._name][2]

    monkeypatch.setattr(mfusepy.platform, 'system', lambda: system)
    monkeypatch.setattr(mfusepy.platform, 'machine', lambda: 'amd64')
    monkeypatch.setattr(mfusepy, 'find_library', fake_find_library)
    monkeypatch.setattr(mfusepy.ctypes, 'CDLL', fake_cdll)
    monkeypatch.setattr(mfusepy, 'get_fuse_version', fake_get_fuse_version)
    monkeypatch.setattr(mfusepy, '_get_fuse_version_patch', fake_get_fuse_version_patch)
    monkeypatch.delenv('FUSE_LIBRARY_PATH', raising=False)
    monkeypatch.delenv('FUSE_LIBRARY_NAME', raising=False)
    return requested


LIBFUSE2 = '/fake/libfuse.so.2'
LIBFUSE3 = '/fake/libfuse3.so.4'


def _mock_linux_runtime(monkeypatch, fuse3_version):
    return _mock_runtime(
        monkeypatch,
        {'fuse': LIBFUSE2, 'fuse3': LIBFUSE3},
        {LIBFUSE2: (2, 9, None), LIBFUSE3: fuse3_version},
    )


def test_netbsd_honors_fuse_library_name(monkeypatch):
    requested = _mock_runtime(
        monkeypatch,
        {'fuse3': '/fake/libfuse3.so'},
        {'/fake/libfuse3.so': (2, 9, None)},
        system='NetBSD',
    )
    monkeypatch.setenv('FUSE_LIBRARY_NAME', 'fuse3')

    context = mfusepy._FuseContext.from_runtime()

    assert context.libfuse._name == '/fake/libfuse3.so'
    assert requested == ['fuse3']


def test_netbsd_falls_back_to_librefuse_soname(monkeypatch):
    requested = _mock_runtime(monkeypatch, {}, {'librefuse.so.2': (2, 9, None)}, system='NetBSD')

    context = mfusepy._FuseContext.from_runtime()

    assert context.libfuse._name == 'librefuse.so.2'
    assert requested == ['refuse']


def test_linux_prefers_known_libfuse3(monkeypatch):
    requested = _mock_linux_runtime(monkeypatch, (3, 18, 3))

    context = mfusepy._FuseContext.from_runtime()

    assert context.libfuse._name == LIBFUSE3
    assert context.fuse_version == (3, 18, 3)
    assert requested == ['fuse3', 'fuse']


@pytest.mark.parametrize(
    'fuse3_version',
    [
        (3, 18, 4),
        (3, 19, 0),
    ],
)
def test_linux_falls_back_to_libfuse2_for_unknown_libfuse3_version(monkeypatch, fuse3_version):
    _mock_linux_runtime(monkeypatch, fuse3_version)

    context = mfusepy._FuseContext.from_runtime()

    assert context.libfuse._name == LIBFUSE2
    assert context.fuse_version[:2] == (2, 9)


def test_linux_uses_unknown_libfuse3_if_libfuse2_is_unavailable(monkeypatch):
    _mock_runtime(monkeypatch, {'fuse3': LIBFUSE3}, {LIBFUSE3: (3, 19, 0)})

    context = mfusepy._FuseContext.from_runtime()

    assert context.libfuse._name == LIBFUSE3


def test_linux_explicit_library_name_is_not_rejected(monkeypatch):
    _mock_linux_runtime(monkeypatch, (3, 19, 0))
    monkeypatch.setenv('FUSE_LIBRARY_NAME', 'fuse3')

    context = mfusepy._FuseContext.from_runtime()

    assert context.libfuse._name == LIBFUSE3


def test_linux_explicit_library_path_is_not_rejected(monkeypatch):
    _mock_linux_runtime(monkeypatch, (3, 19, 0))
    monkeypatch.setenv('FUSE_LIBRARY_PATH', LIBFUSE3)

    context = mfusepy._FuseContext.from_runtime()

    assert context.libfuse._name == LIBFUSE3


@pytest.mark.parametrize(
    ('fuse_version', 'known'),
    [
        ((3, 0, 0), True),
        ((3, 10, 9), True),
        ((3, 16, 2), True),
        ((3, 17, 5), True),
        ((3, 18, 3), True),
        ((3, 18, 4), False),
        ((3, 19, 0), False),
        ((2, 9, 9), False),
    ],
)
def test_known_libfuse3_versions(fuse_version, known):
    assert mfusepy._is_known_libfuse3_version(fuse_version) == known


def test_expected_fuse_major():
    expected = os.environ.get('MFUSEPY_EXPECT_FUSE_MAJOR')
    if expected is None:
        pytest.skip("MFUSEPY_EXPECT_FUSE_MAJOR is not set.")
    assert mfusepy.fuse_version_major == int(expected)

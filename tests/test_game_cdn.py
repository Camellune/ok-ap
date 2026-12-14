import gzip
import hashlib
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import requests

from tools.game_assets import YOO_MANIFEST_MAGIC, xor_transform_mmap
from tools.game_cdn import GameResources


def _manifest(version="123", payload=b"abcde", offset=1, crc=None):
    def string(value):
        return struct.pack("<H", len(value)) + value.encode("ascii")

    return b"".join(
        (
            struct.pack("<I", YOO_MANIFEST_MAGIC),
            string("2.3.1"),
            bytes(11),
            string(""),
            string("default_package"),
            string(version),
            string(""),
            struct.pack("<i6i", 1, 0, 1, 0, 0, 0, 0),
            struct.pack("<ii", 0, 1),
            struct.pack(
                "<qIiiiiiIqIiBBBB",
                3,
                zlib.crc32(payload[1:4]) if crc is None else crc,
                0,
                0,
                0,
                0,
                1,
                0,
                offset,
                0,
                0,
                0,
                0,
                0,
                0,
            ),
            struct.pack("<iii", 0, 0, 1),
            # Base38 string "a.r"
            struct.pack("<QQQQqII", (11 * 38 + 37) * 38 + 28, 0, 0, 0, len(payload), 0, zlib.crc32(payload)),
        )
    )


def _response(body):
    context = MagicMock()
    context.__enter__.return_value.iter_content.return_value = [body[:2], body[2:]]
    return context


def _responses(manifest):
    return [_response(hashlib.md5(manifest).hexdigest().encode("ascii")), _response(gzip.compress(manifest))]


class GameCdnTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)

    @patch("tools.game_cdn.requests.get")
    def test_verified_slices_offline_reuse_and_cache_repair(self, get):
        get.side_effect = [*_responses(_manifest()), _response(b"abcde")]
        resources = GameResources("cn", "123", self.cache)
        self.assertEqual(resources.read_bundle(resources.textures.assets[0]), b"bcd")
        self.assertEqual(
            [call.args[0].rsplit("/", 1)[-1] for call in get.call_args_list],
            ["00_default_package_123.hash", "00_default_package_123.bytes", "a.r"],
        )
        cached = GameResources("cn", "123", self.cache)
        self.assertEqual(cached.read_bundle(cached.textures.assets[0]), b"bcd")
        self.assertEqual(get.call_count, 3)
        (cached.directory / "default_package" / "a.r").write_bytes(b"abcdf")
        get.side_effect = [_response(b"ab"), _response(b"abcde")]
        repaired = GameResources("cn", "123", self.cache)
        self.assertEqual(repaired.read_bundle(repaired.textures.assets[0]), b"bcd")
        self.assertEqual(get.call_count, 5)

    @patch("tools.game_cdn.requests.get")
    def test_mixed_versions_and_bad_manifest_digest_are_rejected(self, get):
        get.side_effect = _responses(_manifest(version="124"))
        with self.assertRaisesRegex(ValueError, "版本"):
            GameResources("jp", "123", self.cache).manifest("default_package")
        self.assertIn("/0release_default_package_123.hash", get.call_args_list[0].args[0])
        get.side_effect = [_response(b"0" * 32)] + [_response(b"bad") for _ in range(3)]
        resources = GameResources("cn", "123", self.cache)
        with self.assertRaisesRegex(RuntimeError, "校验失败"):
            resources.manifest("default_package")
        self.assertFalse(list(resources.directory.rglob("*.bytes")))

    @patch("tools.game_cdn.requests.get")
    def test_slice_bounds_and_crc(self, get):
        get.side_effect = _responses(_manifest(offset=4))
        resources = GameResources("cn", "123", self.cache)
        with self.assertRaisesRegex(ValueError, "越界"):
            resources.read_bundle(resources.textures.assets[0])
        self.assertEqual(get.call_count, 2)
        get.side_effect = [*_responses(_manifest(crc=0)), _response(b"abcde")]
        resources = GameResources("jp", "123", self.cache)
        with self.assertRaisesRegex(ValueError, "切片校验失败"):
            resources.read_bundle(resources.textures.assets[0])

    @patch("tools.game_cdn.requests.get")
    def test_invalid_paths_and_missing_version_do_not_fall_back(self, get):
        with self.assertRaises(ValueError):
            GameResources("cn", "../123", self.cache)
        resources = GameResources("cn", "123", self.cache)
        with self.assertRaises(ValueError):
            resources.manifest("../default_package")
        get.assert_not_called()
        response = requests.Response()
        response.status_code = 404
        get.side_effect = requests.HTTPError(response=response)
        with self.assertRaisesRegex(RuntimeError, "资源版本"):
            resources.manifest("default_package")
        self.assertEqual(get.call_count, 1)

    def test_xor_uses_absolute_page_position_across_pattern_boundary(self):
        key = np.random.default_rng(123).integers(0, 256, size=4096, dtype=np.uint8)
        start = 4096 * 255 + 3911
        length = 4096 * 257 + 153
        actual = xor_transform_mmap(bytes(length), start, key)
        for i in (0, 184, 185, 186, 4097, 4096 * 256 - 1, 4096 * 256, length - 1):
            pos = start + i
            self.assertEqual(actual[i], key[(pos + int(key[(pos // 4096) % 256])) % 4096])

"""Phase 18 Z1-Z7: zstd backend detection, limits and fail-closed behavior.

Only the external backend is exercised with a real binary. If no zstd is
available the backend tests are skipped; the fail-closed tests always run.
`zstandard` is never imported by the product or by these tests.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import zstd_backend as zb  # noqa: E402

ZSTD_CANDIDATES = (
    os.environ.get("AGENTTRANSFER_ZSTD"),
    os.environ.get("ZSTD_BIN"),
    os.environ.get("ZSTD"),
    str(ROOT / "tools" / "zstd" / "zstd.exe"),
    r"C:\Program Files\zstd\zstd.exe",
)


def find_zstd() -> Path | None:
    for value in ZSTD_CANDIDATES:
        if value and Path(value).is_file():
            return Path(value)
    found = shutil.which("zstd")
    return Path(found) if found else None


ZSTD = find_zstd()


class HangingProcess:
    def __init__(self, *_args, **_kwargs):
        self.returncode = None
        self.killed = False

    def poll(self):
        return None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        self.returncode = -9
        return self.returncode


class ZstdBackendTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="agenttransfer-zstd-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)

    def require_zstd(self) -> Path:
        if ZSTD is None:
            self.skipTest("没有可用的外部 zstd；跳过真实解压测试")
        return ZSTD

    def compress(self, raw: bytes, name: str = "sample.jsonl.zst") -> Path:
        zstd = self.require_zstd()
        source = self.temp / "raw.jsonl"
        source.write_bytes(raw)
        target = self.temp / name
        subprocess.run(
            [str(zstd), "-q", "-f", "-o", str(target), str(source)],
            check=True,
            shell=False,
            timeout=30,
        )
        return target

    def sample_raw(self, records: list[dict]) -> bytes:
        return (
            "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
            + "\n"
        ).encode("utf-8")

    def test_z0_product_does_not_import_zstandard(self) -> None:
        source = Path(zb.__file__).read_text(encoding="utf-8")
        self.assertNotIn("import zstandard", source)
        self.assertNotIn("from zstandard", source)

    def test_z0b_bundled_backend_is_usable(self) -> None:
        bundled = zb.bundled_zstd_path()
        if bundled is None:
            self.skipTest("非 Windows 或没有随包 zstd")
        backend = zb.detect_backend(str(bundled))
        self.assertTrue(backend.available, backend.info())
        self.assertEqual(backend.kind, "external")
        self.assertTrue(Path(backend.path).is_file())

    def test_z0c_detect_backend_falls_back_to_bundled(self) -> None:
        bundled = zb.bundled_zstd_path()
        if bundled is None:
            self.skipTest("非 Windows 或没有随包 zstd")
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in zb._ENV_NAMES:
                os.environ.pop(name, None)
            with mock.patch.object(zb.shutil, "which", return_value=None):
                backend = zb.detect_backend(None)
        if backend.kind == "stdlib":
            self.skipTest("stdlib zstd 优先级更高，跳过随包回退断言")
        self.assertTrue(backend.available, backend.info())
        self.assertEqual(Path(backend.path).resolve(), bundled.resolve())

    def test_z0d_bundled_backend_decompresses(self) -> None:
        bundled = zb.bundled_zstd_path()
        if bundled is None:
            self.skipTest("非 Windows 或没有随包 zstd")
        raw = self.sample_raw([{"i": 1}, {"i": 2}])
        source = self.temp / "raw.jsonl"
        source.write_bytes(raw)
        target = self.temp / "bundled.jsonl.zst"
        subprocess.run(
            [str(bundled), "-q", "-f", "-o", str(target), str(source)],
            check=True,
            shell=False,
            timeout=30,
        )
        result = zb.probe_sample(target, backend=zb.detect_backend(str(bundled)))
        self.assertEqual(result["records"], 2)
        self.assertEqual(result["decompressed_bytes"], len(raw))
        self.assertEqual(result["invalid_lines"], 0)

    def test_z1_no_backend_fails_closed(self) -> None:
        backend = zb.Backend(
            kind="none", available=False, reason="zstd_backend_missing"
        )
        target = self.temp / "missing.zst"
        target.write_bytes(zb.ZSTD_MAGIC)
        with self.assertRaises(zb.ZstdError) as caught:
            backend.decompress_to_bytes(target)
        self.assertEqual(caught.exception.code, "zstd_backend_unavailable")
        with mock.patch.object(zb, "detect_backend", return_value=backend):
            document = zb.probe_document(sample=target)
        self.assertEqual(document["status"], "unavailable")
        self.assertEqual(document["error_code"], "zstd_backend_unavailable")
        self.assertIsNone(document["sample"])
        self.assertFalse(backend.info()["available"])

    def test_z2_external_backend_hashes_and_line_numbers(self) -> None:
        self.require_zstd()
        raw = self.sample_raw([{"i": 1}, {"i": 2}, {"i": 3}])
        path = self.compress(raw)
        backend = zb.detect_backend(ZSTD)
        self.assertTrue(backend.available, backend.info())
        result = zb.probe_sample(path, backend=backend)
        self.assertEqual(result["records"], 3)
        self.assertEqual(result["line_numbers"], [1, 2, 3])
        self.assertEqual(result["invalid_lines"], 0)
        self.assertEqual(
            result["compressed_sha256"],
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            result["decompressed_sha256"], hashlib.sha256(raw).hexdigest()
        )
        self.assertEqual(result["decompressed_bytes"], len(raw))

    def test_z3_external_timeout_is_killed(self) -> None:
        target = self.temp / "hang.zst"
        target.write_bytes(zb.ZSTD_MAGIC + b"hang")
        backend = zb.Backend(kind="external", available=True, path="fake-zstd")
        process = HangingProcess()
        with mock.patch.object(zb.subprocess, "Popen", return_value=process):
            with self.assertRaises(zb.ZstdError) as caught:
                backend.decompress_to_bytes(target, timeout=1)
        self.assertEqual(caught.exception.code, "rollout_timeout")
        self.assertTrue(process.killed)

    def test_z4_compressed_limit_is_enforced(self) -> None:
        target = self.temp / "large.zst"
        target.write_bytes(zb.ZSTD_MAGIC + b"x" * 32)
        backend = zb.Backend(kind="external", available=True, path="fake-zstd")
        with mock.patch.object(zb, "MAX_COMPRESSED_BYTES", 8):
            with self.assertRaises(zb.ZstdError) as caught:
                backend.decompress_to_bytes(target)
        self.assertEqual(caught.exception.code, "rollout_too_large")

    def test_z4b_decompressed_limit_is_enforced(self) -> None:
        self.require_zstd()
        path = self.compress(self.sample_raw([{"text": "a" * 4096}]))
        backend = zb.detect_backend(ZSTD)
        with self.assertRaises(zb.ZstdError) as caught:
            backend.decompress_to_bytes(path, max_bytes=128)
        self.assertEqual(caught.exception.code, "rollout_too_large")

    def test_z5_corrupt_frame_is_not_partial(self) -> None:
        self.require_zstd()
        target = self.temp / "corrupt.zst"
        target.write_bytes(zb.ZSTD_MAGIC + b"this is not a zstd frame")
        backend = zb.detect_backend(ZSTD)
        with self.assertRaises(zb.ZstdError) as caught:
            backend.decompress_to_bytes(target)
        self.assertEqual(caught.exception.code, "rollout_corrupt")

    def test_z6_multiframe_is_fully_decompressed(self) -> None:
        self.require_zstd()
        first = self.compress(self.sample_raw([{"i": 1}, {"i": 2}]), "one.zst")
        second = self.compress(self.sample_raw([{"i": 3}, {"i": 4}]), "two.zst")
        combined = self.temp / "multi.zst"
        combined.write_bytes(first.read_bytes() + second.read_bytes())
        result = zb.probe_sample(combined, backend=zb.detect_backend(ZSTD))
        self.assertEqual(result["records"], 4)
        self.assertEqual(result["line_numbers"], [1, 2, 3, 4])

    def test_z7_non_zstd_is_rejected(self) -> None:
        target = self.temp / "plain.zst"
        target.write_text("not compressed\n", encoding="utf-8")
        backend = zb.Backend(kind="external", available=True, path="fake-zstd")
        with self.assertRaises(zb.ZstdError) as caught:
            backend.decompress_to_bytes(target)
        self.assertEqual(caught.exception.code, "unsupported_rollout_format")


if __name__ == "__main__":
    unittest.main(verbosity=2)

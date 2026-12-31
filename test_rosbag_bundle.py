"""Exercise integrity bundles through the CLI without ROS."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_rosbag_compare import batch, record


ROOT = Path(__file__).resolve().parent


class BundleTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.base = self.root / "bundle"
        self.base.mkdir()
        (self.base / "reports").mkdir()
        self.baseline = self.base / "reports" / "baseline.json"
        self.current = self.base / "reports" / "current.json"
        self.manifest = self.base / "qa.json"
        self.baseline.write_text(json.dumps(batch(record("survey-01"))), encoding="utf-8")
        self.current.write_text(json.dumps(batch(record("survey-01", 1))), encoding="utf-8")

    def cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, str(ROOT / "rosbag_bundle.py"), *map(str, args)],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        return json.loads(result.stdout)

    def create(self, destination=None, expected=0):
        return self.cli("create", destination or self.manifest, "reports/baseline.json",
                        "reports/current.json", expected=expected)

    def manifest_json(self):
        return json.loads(self.manifest.read_bytes())

    def replace_manifest(self, manifest):
        self.manifest.write_text(json.dumps(manifest), encoding="utf-8")

    def test_deterministic_creation_and_comparison_digest(self):
        self.assertEqual(self.create()["comparison_summary"]["regression"], 1)
        other = self.base / "copy.json"
        self.create(other)
        self.assertEqual(other.read_bytes(), self.manifest.read_bytes())
        manifest = self.manifest_json()
        for role, path in [("baseline", self.baseline), ("current", self.current)]:
            self.assertEqual(manifest["reports"][role], {
                "path": f"reports/{role}.json", "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            })
        result = subprocess.run(
            [sys.executable, str(ROOT / "rosbag_compare.py"), str(self.baseline), str(self.current)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 1)
        canonical = json.dumps(json.loads(result.stdout), sort_keys=True, separators=(",", ":"))
        self.assertEqual(manifest["comparison"]["result_sha256"],
                         hashlib.sha256(canonical.encode("utf-8")).hexdigest())
        self.assertEqual(self.cli("verify", self.manifest)["status"], "verified")
        self.assertIn("already exists", self.create(expected=1)["message"])
        self.assertEqual(other.read_bytes(), self.manifest.read_bytes())

    def test_portable_after_moving_entire_bundle(self):
        self.create()
        relocated = self.root / "relocated"
        self.base.rename(relocated)
        self.assertEqual(self.cli("verify", relocated / self.manifest.name)["status"], "verified")

    def test_changed_report_bytes_fail_even_with_same_json(self):
        self.create()
        self.current.write_bytes(self.current.read_bytes() + b"\n")
        self.assertIn("current report SHA-256 mismatch",
                      self.cli("verify", self.manifest, expected=1)["message"])

    def test_missing_files_and_changed_result_digest_fail(self):
        self.assertIn("manifest is missing", self.cli("verify", self.manifest, expected=1)["message"])
        self.create()
        manifest = self.manifest_json()
        manifest["comparison"]["result_sha256"] = "0" * 64
        self.replace_manifest(manifest)
        self.assertIn("reproduced comparison SHA-256 mismatch",
                      self.cli("verify", self.manifest, expected=1)["message"])
        self.baseline.unlink()
        self.assertIn("baseline report is missing", self.cli("verify", self.manifest, expected=1)["message"])

    def test_rejects_traversal_and_absolute_paths_in_both_modes(self):
        self.create()
        original = self.manifest_json()
        for invalid in ("../outside.json", "reports/../../outside.json",
                        "/outside.json", "C:/outside.json", r"..\outside.json"):
            with self.subTest(invalid=invalid):
                out = self.base / "rejected.json"
                self.cli("create", out, invalid, "reports/current.json", expected=2)
                self.assertFalse(out.exists())
                original["reports"]["baseline"]["path"] = invalid
                self.replace_manifest(original)
                self.cli("verify", self.manifest, expected=2)

    def test_rejects_report_symlink_escaping_manifest_directory(self):
        outside = self.root / "outside.json"
        outside.write_bytes(self.baseline.read_bytes())
        try:
            (self.base / "link.json").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("file symlinks are unavailable")
        self.assertIn("outside the manifest directory",
                      self.cli("create", self.manifest, "link.json",
                               "reports/current.json", expected=2)["message"])

    def test_invalid_report_or_comparison_policy(self):
        self.current.write_bytes(b"{")
        self.assertIn("invalid current report", self.create(expected=2)["message"])
        self.assertFalse(self.manifest.exists())
        self.current.write_bytes(self.baseline.read_bytes())
        self.create()
        manifest = self.manifest_json()
        manifest["comparison"]["policy"] = "different-policy"
        self.replace_manifest(manifest)
        self.assertIn("unsupported comparison settings",
                      self.cli("verify", self.manifest, expected=2)["message"])
        self.manifest.write_text('{"bundle_schema":1,"bundle_schema":1}', encoding="utf-8")
        self.assertIn("unique keys", self.cli("verify", self.manifest, expected=2)["message"])

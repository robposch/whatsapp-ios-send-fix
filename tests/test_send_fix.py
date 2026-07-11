"""Regression tests for the WhatsApp send-fix scripts.

Guards two behaviours that previously broke on severely-corrupt databases:
  * wa_fix_send.quick_check_ok must return False (not crash) when SQLite raises
    "database disk image is malformed".
  * wa_send_diagnose.quick_check must classify that as MALFORMED (the bug),
    not a generic ERROR.

Plus a privacy gate: the synthetic fixtures (and their .recover output) must
contain no JIDs / phone numbers.

Also guards the two follow-up fixes:
  * wa_fix_send.require_sqlite3_cli must exit with install guidance when the
    `sqlite3` CLI is absent (issue #2: WinError 2 on Windows), not crash.
  * wa_fix_send.aes_cbc_decrypt_tolerant must decrypt a truncated/corrupt infra
    DB without asserting on the size mismatch (issue #3: AssertionError from
    iphone_backup_decrypt), so recovery can proceed.
  * a healthy backup must make wa_fix_send report "nothing to fix" and exit 0,
    not exit 1 via sys.exit — a clean bill of health is not a failure.

Run:  python3 -m unittest discover tests
"""
import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, HERE)  # so infra_schema / build_fixture / pii_scan import

import build_fixture  # noqa: E402
import pii_scan  # noqa: E402


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wa_fix = _load("wa_fix_send", "wa_fix_send.py")
wa_diag = _load("wa_send_diagnose", "wa_send_diagnose.py")


class InfraFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="wa_fixture_")
        cls.valid = build_fixture.build_valid(os.path.join(cls.tmp, "infra_valid.sqlite"))
        cls.malformed = build_fixture.build_malformed(os.path.join(cls.tmp, "infra_malformed.sqlite"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_fixtures_have_no_pii(self):
        self.assertEqual(pii_scan.scan(self.valid), [])
        self.assertEqual(pii_scan.scan(self.malformed), [])
        # The salvaged output must also be clean.
        rec = subprocess.run(["sqlite3", self.malformed, ".recover"],
                             capture_output=True, text=True).stdout
        out = os.path.join(self.tmp, "recovered.sqlite")
        subprocess.run(["sqlite3", out], input=rec, text=True, check=True)
        self.assertEqual(pii_scan.scan(out), [])

    def test_quick_check_ok_false_on_malformed(self):
        # Must not raise; severe corruption -> False so callers proceed to recover.
        self.assertFalse(wa_fix.quick_check_ok(self.malformed))

    def test_quick_check_ok_true_on_valid(self):
        self.assertTrue(wa_fix.quick_check_ok(self.valid))

    def test_diagnose_classifies_malformed(self):
        status, _detail = wa_diag.quick_check(self.malformed)
        self.assertEqual(status, "MALFORMED")

    def test_diagnose_classifies_valid_ok(self):
        status, _detail = wa_diag.quick_check(self.valid)
        self.assertEqual(status, "OK")

    def test_recover_salvages_malformed(self):
        out = os.path.join(self.tmp, "salvaged.sqlite")
        with open(self.malformed, "rb") as f:
            data = f.read()
        wa_fix.sqlite_recover(data, out)  # raises on failure
        self.assertTrue(wa_fix.quick_check_ok(out))


class HealthyBackupTests(unittest.TestCase):
    """A healthy backup must return cleanly (exit 0), not sys.exit(1)."""

    def test_fix_unencrypted_returns_cleanly_when_already_ok(self):
        tmp = tempfile.mkdtemp(prefix="wa_healthy_")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        fid = "ab" * 20
        os.makedirs(os.path.join(tmp, fid[:2]))
        build_fixture.build_valid(os.path.join(tmp, fid[:2], fid))
        con = sqlite3.connect(os.path.join(tmp, "Manifest.db"))
        con.execute("CREATE TABLE Files "
                    "(fileID TEXT, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
        con.execute("INSERT INTO Files VALUES (?,?,?,?,?)",
                    (fid, "AppDomainGroup-group.net.whatsapp.WhatsApp.shared",
                     wa_fix.INFRA_RELPATH, 1, b""))
        con.commit()
        con.close()
        try:
            wa_fix.fix_unencrypted(tmp, apply=False)  # must not raise SystemExit
        except SystemExit as e:
            self.fail(f"healthy backup exited with SystemExit({e.code})")


class Sqlite3CliMissingTests(unittest.TestCase):
    """Issue #2: a missing `sqlite3` CLI must give guidance, not WinError 2."""

    def test_require_sqlite3_cli_exits_cleanly_when_missing(self):
        with mock.patch.object(wa_fix.shutil, "which", return_value=None):
            with self.assertRaises(SystemExit) as ctx:
                wa_fix.require_sqlite3_cli()
        msg = str(ctx.exception)
        self.assertIn("sqlite3", msg)
        self.assertIn("PATH", msg)

    def test_require_sqlite3_cli_returns_path_when_present(self):
        with mock.patch.object(wa_fix.shutil, "which",
                               side_effect=lambda n: "/usr/bin/sqlite3" if n == "sqlite3" else None):
            self.assertEqual(wa_fix.require_sqlite3_cli(), "/usr/bin/sqlite3")


class TolerantDecryptTests(unittest.TestCase):
    """Issue #3: decrypt the infra DB without asserting size, so a truncated /
    corrupt file reaches .recover instead of raising AssertionError."""

    KEY = bytes(range(32))  # deterministic AES-256 key

    def test_roundtrip_matches_plaintext(self):
        data = b"SQLite format 3\x00" + b"payload-bytes" * 40
        ct = wa_fix.aes_cbc_encrypt(data, self.KEY)
        self.assertEqual(wa_fix.aes_cbc_decrypt_tolerant(ct, self.KEY), data)

    def test_truncated_ciphertext_does_not_raise_and_keeps_prefix(self):
        data = b"SQLite format 3\x00" + b"A" * 512
        ct = wa_fix.aes_cbc_encrypt(data, self.KEY)
        truncated = ct[:-16]  # drop the final (padded) block -> size mismatch
        # Must not raise; must return the salvageable leading plaintext.
        out = wa_fix.aes_cbc_decrypt_tolerant(truncated, self.KEY)
        self.assertTrue(data.startswith(out))
        self.assertGreater(len(out), 0)

    def test_ragged_non_block_length_is_tolerated(self):
        data = b"SQLite format 3\x00" + b"B" * 300
        ct = wa_fix.aes_cbc_encrypt(data, self.KEY)
        out = wa_fix.aes_cbc_decrypt_tolerant(ct[:-5], self.KEY)  # not a /16 length
        self.assertTrue(data.startswith(out))


if __name__ == "__main__":
    unittest.main()

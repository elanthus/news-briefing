from __future__ import annotations

import contextlib
import io
import json
import tarfile
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from private_archive import (
    _openssl_executable,
    create_encrypted_archive,
    decrypt_archive,
    restore_corpora_from_tar,
)
from tests.test_briefing_output import fixture_contract


def _restore(payload: bytes, output_dir: Path) -> tuple[Path, ...]:
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "corpora.tar.gz"
        archive.write_bytes(payload)
        return restore_corpora_from_tar(archive, output_dir, date(2026, 8, 20))


class OpenSSLDiscoveryTests(unittest.TestCase):
    def test_path_takes_precedence_over_bundled_openssl(self):
        with patch("private_archive.shutil.which", return_value="custom/openssl.exe") as lookup:
            self.assertEqual(_openssl_executable(), "custom/openssl.exe")
            lookup.assert_called_once_with("openssl")

    def test_windows_bundle_and_missing_executable(self):
        base = Path("Program Files")
        bundled = base / "Git/usr/bin/openssl.exe"
        with (
            patch("private_archive.shutil.which", return_value=None),
            patch("private_archive.os") as windows,
            patch.object(Path, "is_file", autospec=True) as exists,
        ):
            windows.name = "nt"
            windows.environ = {"ProgramFiles": str(base)}
            exists.return_value = True
            self.assertEqual(_openssl_executable(), str(bundled))
            exists.assert_called_once_with(bundled)
            exists.return_value = False
            with self.assertRaisesRegex(RuntimeError, "OpenSSL is required"):
                _openssl_executable()


class PrivateArchiveTests(unittest.TestCase):
    def _corpus_bytes(self, day: str) -> bytes:
        corpus, _config, _projected, _output = fixture_contract()
        corpus["report_date"] = day
        return (json.dumps(corpus, ensure_ascii=False) + "\n").encode("utf-8")

    def test_encrypted_archive_round_trips_without_plaintext_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            corpora = root / "corpora"
            corpora.mkdir()
            source = corpora / "2026-08-20.json"
            source.write_bytes(self._corpus_bytes("2026-08-20"))
            encrypted = root / "corpus-archive.tar.gz.enc"
            plaintext = root / "restored.tar.gz"

            create_encrypted_archive([corpora], encrypted, "test passphrase")
            self.assertNotIn(source.read_bytes(), encrypted.read_bytes())
            decrypt_archive(encrypted, plaintext, "test passphrase")
            restored = restore_corpora_from_tar(
                plaintext, root / "restored", date(2026, 8, 20)
            )

            self.assertEqual(len(restored), 1)
            self.assertEqual(restored[0].read_bytes(), source.read_bytes())

            tampered = bytearray(encrypted.read_bytes())
            tampered[len(tampered) // 2] ^= 1
            encrypted.write_bytes(tampered)
            with self.assertRaisesRegex(ValueError, "authentication failed"):
                decrypt_archive(encrypted, root / "tampered.tar.gz", "test passphrase")

    def test_wrong_passphrase_fails_before_decryption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            corpora = root / "corpora"
            corpora.mkdir()
            (corpora / "2026-08-20.json").write_bytes(
                self._corpus_bytes("2026-08-20")
            )
            encrypted = root / "corpus-archive.tar.gz.enc"
            create_encrypted_archive([corpora], encrypted, "correct passphrase")

            with self.assertRaisesRegex(ValueError, "authentication failed"):
                decrypt_archive(encrypted, root / "wrong.tar.gz", "wrong passphrase")

    def test_restore_refuses_path_traversal_and_unexpected_members(self) -> None:
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            info = tarfile.TarInfo("../corpora/2026-08-20.json")
            content = self._corpus_bytes("2026-08-20")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(
            ValueError, "unexpected private corpus archive member"
        ):
            _restore(payload.getvalue(), Path(directory))

    def test_restore_refuses_report_date_filename_mismatch(self) -> None:
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            directory = tarfile.TarInfo("corpora")
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            content = self._corpus_bytes("2026-08-19")
            info = tarfile.TarInfo("corpora/2026-08-20.json")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(
            ValueError, "report_date does not match"
        ):
            _restore(payload.getvalue(), Path(directory))

    def test_restore_refuses_non_object_corpus_json(self) -> None:
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            directory = tarfile.TarInfo("corpora")
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            content = b"[]"
            info = tarfile.TarInfo("corpora/2026-08-20.json")
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(
            ValueError, "not a JSON object"
        ):
            _restore(payload.getvalue(), Path(directory))

    @staticmethod
    def _tar_members(rows: list[tuple[str, bytes]]) -> bytes:
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            for name, content in rows:
                info = tarfile.TarInfo(name)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))
        return payload.getvalue()

    def test_restore_skips_obsolete_dates_but_preserves_current_bytes(self) -> None:
        old = json.dumps({"schema_version": 6, "report_date": "2026-08-19"}).encode()
        current = self._corpus_bytes("2026-08-20")
        payload = self._tar_members([
            ("corpora/2026-08-19.json", old), ("corpora/2026-08-20.json", current),
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                paths = _restore(payload, root)
            self.assertEqual(
                stdout.getvalue(),
                "Skipping obsolete corpus schema v6: corpora/2026-08-19.json\n",
            )
            self.assertEqual([path.name for path in paths], ["2026-08-20.json"])
            self.assertEqual(paths[0].read_bytes(), current)
            self.assertFalse((root / "2026-08-19.json").exists())

    def test_all_obsolete_archive_restores_an_empty_window(self) -> None:
        old = json.dumps({"schema_version": 6, "report_date": "2026-08-19"}).encode()
        payload = self._tar_members([("corpora/2026-08-19.json", old)])
        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(_restore(payload, Path(directory)), ())
        self.assertIn("Skipping obsolete corpus schema v6", stdout.getvalue())

    def test_restore_labels_impossible_calendar_dates_before_writing(self) -> None:
        for version in (6, 7):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                content = json.dumps({
                    "schema_version": version, "report_date": "2026-02-30",
                }).encode()
                payload = self._tar_members([
                    ("corpora/2026-02-28.json", self._corpus_bytes("2026-02-28")),
                    ("corpora/2026-02-30.json", content),
                ])
                with self.assertRaisesRegex(
                    ValueError, r"invalid calendar date: corpora/2026-02-30\.json"
                ):
                    _restore(payload, Path(directory))
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_obsolete_members_still_require_unique_matching_dates(self) -> None:
        old = json.dumps({"schema_version": 6, "report_date": "2026-08-19"}).encode()
        for rows in ([('corpora/2026-08-20.json', old)],
                     [('corpora/2026-08-19.json', old)] * 2):
            with self.subTest(rows=rows), tempfile.TemporaryDirectory() as directory:
                with (
                    self.assertRaises(ValueError),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    _restore(self._tar_members(rows), Path(directory))
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_restore_refuses_duplicate_dates_before_writing(self) -> None:
        current = self._corpus_bytes("2026-08-19")
        rows = [("corpora/2026-08-19.json", current)] * 2
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "duplicate private corpus archive member"):
                _restore(self._tar_members(rows), Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_invalid_or_future_versions_are_not_skipped(self) -> None:
        for version in (None, True, 0, -1, 8):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                content = json.dumps({"schema_version": version, "report_date": "2026-08-19"}).encode()
                with self.assertRaisesRegex(ValueError, "violates its schema"):
                    _restore(
                        self._tar_members([("corpora/2026-08-19.json", content)]), Path(directory)
                    )

    def test_restore_writes_only_fourteen_days_ending_at_anchor(self) -> None:
        days = ("2026-08-20", "2026-08-07", "2026-08-06", "2026-08-21")
        payload = self._tar_members([
            (f"corpora/{day}.json", self._corpus_bytes(day)) for day in days
        ])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = _restore(payload, root)
            self.assertEqual(
                sorted(path.name for path in paths), ["2026-08-07.json", "2026-08-20.json"]
            )
            self.assertEqual(
                sorted(path.name for path in root.iterdir()),
                ["2026-08-07.json", "2026-08-20.json"],
            )

    def test_archive_with_only_out_of_window_dates_restores_an_empty_window(self) -> None:
        payload = self._tar_members([
            ("corpora/2026-08-06.json", self._corpus_bytes("2026-08-06")),
        ])
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(_restore(payload, Path(directory)), ())
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_obsolete_member_outside_the_window_is_skipped_not_rejected(self) -> None:
        old = json.dumps({"schema_version": 6, "report_date": "2026-08-06"}).encode()
        current = self._corpus_bytes("2026-08-20")
        payload = self._tar_members([
            ("corpora/2026-08-06.json", old), ("corpora/2026-08-20.json", current),
        ])
        with tempfile.TemporaryDirectory() as directory:
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                paths = _restore(payload, Path(directory))
            self.assertEqual(
                stdout.getvalue(),
                "Skipping obsolete corpus schema v6: corpora/2026-08-06.json\n",
            )
            self.assertEqual([path.name for path in paths], ["2026-08-20.json"])

    def test_restored_size_limit_counts_members_outside_the_window(self) -> None:
        current = self._corpus_bytes("2026-08-20")
        payload = self._tar_members([
            ("corpora/2026-08-20.json", current),
            ("corpora/2026-08-06.json", self._corpus_bytes("2026-08-06")),
        ])
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("private_archive.MAX_RESTORED_BYTES", len(current)),
            self.assertRaisesRegex(ValueError, "exceeds the restored-size limit"),
        ):
            _restore(payload, Path(directory))

    def test_restore_validates_members_outside_the_window(self) -> None:
        payload = self._tar_members([
            ("corpora/2026-08-20.json", self._corpus_bytes("2026-08-20")),
            ("corpora/2026-08-06.json", b"{not a corpus"),
        ])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "invalid JSON"):
                _restore(payload, Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == "__main__":
    unittest.main()

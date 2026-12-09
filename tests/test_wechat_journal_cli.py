"""The journal command is inspection only; it cannot create an upload client."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from wechat_studio.cli import main


class JournalCLITests(unittest.TestCase):
    def test_reserved_journal_lock_and_sidecar_outputs_are_refused_before_inspection(self):
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / "journal.sqlite3"
            journal.write_bytes(b"SQLite format 3\0synthetic-journal")
            (Path(root) / "nested").mkdir()
            before = journal.read_bytes()
            for suffix in ("", ".api.lock", "-wal", "-shm", "-journal"):
                target = Path(str(journal) + suffix)
                for candidate in (target, Path(root) / "nested" / ".." / target.name):
                    with self.subTest(suffix=suffix, candidate=candidate), \
                            patch("wechat_studio.wechat_journal.inspect_journal") as inspect, \
                            contextlib.redirect_stdout(io.StringIO()):
                        code = main(["wechat-journal", "--journal", str(journal), "--output", str(candidate)])
                    self.assertEqual(code, 2)
                    inspect.assert_not_called()
                    self.assertEqual(journal.read_bytes(), before)
                    if suffix:
                        self.assertFalse(target.exists())

    def test_existing_output_or_hardlink_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as root:
            journal = Path(root) / "journal.sqlite3"
            journal.write_bytes(b"synthetic-journal")
            ordinary, linked = Path(root) / "existing.json", Path(root) / "alias.sqlite3"
            ordinary.write_bytes(b"keep existing summary")
            os.link(journal, linked)
            for target in (ordinary, linked):
                before = target.read_bytes()
                with self.subTest(target=target.name), \
                        patch("wechat_studio.wechat_journal.inspect_journal") as inspect, \
                        contextlib.redirect_stdout(io.StringIO()):
                    code = main(["wechat-journal", "--journal", str(journal), "--output", str(target)])
                self.assertEqual(code, 2)
                inspect.assert_not_called()
                self.assertEqual(target.read_bytes(), before)
            self.assertEqual(journal.read_bytes(), b"synthetic-journal")

    def test_output_created_after_precheck_is_preserved_by_atomic_no_clobber_write(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "summary.json"

            def inspect(*args, **kwargs):
                target.write_bytes(b"created by another writer")
                return {"history_valid": True, "pending_operation_count": 0}

            with patch("wechat_studio.wechat_journal.inspect_journal", side_effect=inspect), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                code = main(["wechat-journal", "--journal", str(Path(root) / "journal.sqlite3"),
                             "--output", str(target)])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue()), {"error": "output_already_exists"})
            self.assertEqual(target.read_bytes(), b"created by another writer")
            self.assertEqual(list(Path(root).iterdir()), [target])

    def test_pending_or_invalid_snapshot_returns_blocked_without_workflow(self):
        for valid, pending, expected in ((True, 0, 0), (True, 2, 3), (False, 0, 3)):
            result = {"history_valid": valid, "pending_operation_count": pending,
                      "network_calls": 0, "credentials_read": False, "state_mutations": 0}
            with tempfile.TemporaryDirectory() as root, \
                    patch("wechat_studio.cli.Workflow", side_effect=AssertionError("workflow forbidden")), \
                    patch("wechat_studio.wechat_journal.inspect_journal", return_value=result) as inspect, \
                    patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                state, target = Path(root) / "state.sqlite3", Path(root) / "summary.json"
                code = main(["--state", str(state), "wechat-journal", "--journal", str(Path(root)/"journal"),
                             "--output", str(target), "--account-fingerprint", "wechat-account-"+"a"*64])
                self.assertEqual(code, expected)
                self.assertEqual(json.loads(output.getvalue()), result)
                self.assertEqual(json.loads(target.read_text()), result)
                self.assertFalse(state.exists())
                inspect.assert_called_once_with(str(Path(root)/"journal"),
                                                 expected_account="wechat-account-"+"a"*64)

    def test_missing_journal_does_not_create_state_or_adapter(self):
        with tempfile.TemporaryDirectory() as root, \
                patch("wechat_studio.cli.Workflow", side_effect=AssertionError("workflow forbidden")), \
                patch("wechat_studio.wechat_api.WechatAPIAdapter", side_effect=AssertionError("adapter forbidden")), \
                patch("socket.socket", side_effect=AssertionError("network forbidden")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            state = Path(root) / "nested" / "state.sqlite3"
            main(["--state", str(state), "wechat-journal", "--journal", str(Path(root)/"missing.sqlite3")])
            self.assertFalse(state.parent.exists())
            self.assertEqual(list(Path(root).iterdir()), [])
            data = json.loads(output.getvalue())
            self.assertFalse(data.get("history_valid", False))


if __name__ == "__main__":
    unittest.main()

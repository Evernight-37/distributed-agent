import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_harness import executors
from agent_harness.common import write_json


_ACCOUNT = b"version: 1\nrecords:\n  deepseek-account-platform/default:\n    kind: grant\n    payload: {}\n"


class DshLocalAuthTests(unittest.TestCase):
    def test_account_store_is_read_without_mixing_it_with_session_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            personal = root / "personal"
            personal.mkdir()
            source = personal / ".credentials.yaml"
            source.write_bytes(_ACCOUNT)
            receiver = root / "receiver"
            with patch.dict("os.environ", {"DSH_HOME": str(personal)}):
                env = executors.child_environment(receiver, kind=executors.DSH)
                home = receiver / "executor-state" / "dsh"
                self.assertEqual(Path(env["DSH_HOME"]), home)
                with executors.dsh_local_auth(receiver) as (provider, staged):
                    self.assertEqual(provider, "deepseek-account")
                    self.assertNotEqual(staged, source)
                    self.assertFalse(staged.is_relative_to(home))
                    self.assertEqual(staged.read_bytes(), _ACCOUNT)
                    configured = {row["id"]: row for row in executors.dsh_auth_patch(provider, staged)}
                    self.assertFalse(configured["authorization"]["disabled"])
                    self.assertFalse(configured["deepseek-account"]["disabled"])
                    self.assertEqual(Path(configured["credentials"]["config"]["path"]), staged)
                    staged.unlink()
                self.assertEqual(source.read_bytes(), _ACCOUNT)
                self.assertFalse(staged.parent.exists())
                self.assertFalse((home / ".credentials.yaml").exists())

    def test_preserves_an_explicit_provider_and_supports_environment_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / ".credentials.yaml"
            source.write_bytes(_ACCOUNT)
            with patch.dict("os.environ", {"DSH_HOME": directory, "DEEPSEEK_API_KEY": "fixture"}):
                write_json(root / "executor.json", {"provider": "deepseek-official"})
                with executors.dsh_local_auth(root) as (provider, staged):
                    self.assertEqual(provider, "deepseek-official")
                    self.assertTrue(staged.is_file())
                source.unlink()
                with executors.dsh_local_auth(root) as auth:
                    self.assertEqual(auth, ("deepseek-official", None))
                self.assertEqual(executors.child_environment(root, kind=executors.DSH)["DEEPSEEK_API_KEY"], "fixture")

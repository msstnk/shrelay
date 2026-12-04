"""First-run config behaviour: generation exits, existing config starts."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from shrelay.config import parse_and_validate_args


class TestFirstRun(unittest.TestCase):
    def test_generates_config_and_exits(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "shrelay.json"
            with self.assertRaises(SystemExit) as cm:
                parse_and_validate_args(
                    ["--config", str(cfg), "--cwd", td]
                )
            self.assertEqual(cm.exception.code, 0)
            self.assertTrue(cfg.exists())
            self.assertEqual(oct(cfg.stat().st_mode & 0o777), "0o600")
            data = json.loads(cfg.read_text())
            self.assertIsInstance(data["auth_token"], str)
            self.assertNotEqual(data["auth_token"], "")
            self.assertEqual(data["access_team_domain"], "")
            self.assertEqual(data["access_aud"], "")

    def test_existing_config_starts(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "shrelay.json"
            cfg.write_text(
                json.dumps(
                    {
                        "auth_token": "tok",
                        "cwd": td,
                        "shell": "bash -c",
                        "extra_allowed_dirs": [],
                        "access_common_name": "",
                    }
                )
            )
            os.chmod(cfg, 0o600)
            args, _nets, _shell, root = parse_and_validate_args(
                ["--config", str(cfg), "--cwd", td]
            )
            self.assertEqual(args.auth_token, "tok")
            self.assertEqual(root, Path(td).resolve())


if __name__ == "__main__":
    unittest.main()

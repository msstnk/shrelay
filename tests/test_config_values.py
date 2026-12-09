"""Config file values for CLI options: precedence and validation."""
import json
import tempfile
import unittest
from pathlib import Path

from shrelay.config import parse_and_validate_args


def write_config(td: str, extra: dict) -> Path:
    cfg = Path(td) / "shrelay.json"
    data = {"auth_token": "test-token", "cwd": td}
    data.update(extra)
    cfg.write_text(json.dumps(data), encoding="utf-8")
    return cfg


class TestConfigValues(unittest.TestCase):
    def test_first_run_writes_all_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "shrelay.json"
            with self.assertRaises(SystemExit) as cm:
                parse_and_validate_args(["--config", str(cfg), "--cwd", td])
            self.assertEqual(cm.exception.code, 0)
            data = json.loads(cfg.read_text())
            self.assertEqual(data["host"], "127.0.0.1")
            self.assertEqual(data["port"], 8765)
            self.assertEqual(data["allow_cidr"], [])
            self.assertEqual(data["default_wait"], 5.0)
            self.assertEqual(data["max_wait"], 60.0)
            self.assertEqual(data["session_ttl"], 300.0)
            self.assertEqual(data["term_grace"], 5.0)
            self.assertEqual(data["max_sessions"], 32)
            self.assertEqual(data["max_output_bytes"], 10485760)
            self.assertEqual(data["max_total_bytes"], 209715200)
            self.assertEqual(data["max_file_bytes"], 104857600)
            self.assertEqual(data["extra_allowed_dirs"], ["/tmp"])
            self.assertIn("access_common_name", data)

    def test_first_run_records_cli_overrides(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "shrelay.json"
            with self.assertRaises(SystemExit) as cm:
                parse_and_validate_args(
                    ["--config", str(cfg), "--cwd", td, "--port", "7777"]
                )
            self.assertEqual(cm.exception.code, 0)
            data = json.loads(cfg.read_text())
            self.assertEqual(data["port"], 7777)

    def test_config_values_are_used(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(
                td,
                {
                    "host": "127.0.0.1",
                    "port": 9999,
                    "default_wait": 2.5,
                    "max_sessions": 4,
                },
            )
            args, networks, shell_argv, root_dir = parse_and_validate_args(
                ["--config", str(cfg)]
            )
            self.assertEqual(args.port, 9999)
            self.assertEqual(args.default_wait, 2.5)
            self.assertEqual(args.max_sessions, 4)
            # Unset keys fall back to the built-in defaults.
            self.assertEqual(args.max_wait, 60.0)
            self.assertEqual(args.max_file_bytes, 104857600)
            self.assertEqual(args.allow_cidr, [])

    def test_cli_overrides_config(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {"port": 9999, "default_wait": 2.5})
            args, _, _, _ = parse_and_validate_args(
                ["--config", str(cfg), "--port", "8888"]
            )
            self.assertEqual(args.port, 8888)
            self.assertEqual(args.default_wait, 2.5)

    def test_allow_cidr_from_config(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(
                td, {"host": "0.0.0.0", "allow_cidr": ["10.0.0.0/8"]}
            )
            args, networks, _, _ = parse_and_validate_args(
                ["--config", str(cfg)]
            )
            self.assertEqual(len(networks), 1)
            self.assertEqual(str(networks[0]), "10.0.0.0/8")

    def test_allow_cidr_from_cli(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {})
            args, networks, _, _ = parse_and_validate_args(
                [
                    "--config",
                    str(cfg),
                    "--host",
                    "0.0.0.0",
                    "--allow-cidr",
                    "192.168.0.0/16",
                ]
            )
            self.assertEqual(args.allow_cidr, ["192.168.0.0/16"])
            self.assertEqual(len(networks), 1)

    def test_non_loopback_without_cidr_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {"host": "0.0.0.0"})
            with self.assertRaises(SystemExit) as cm:
                parse_and_validate_args(["--config", str(cfg)])
            self.assertEqual(cm.exception.code, 2)

    def test_wrong_types_rejected(self):
        cases = [
            {"port": "9999"},
            {"max_sessions": True},
            {"allow_cidr": "10.0.0.0/8"},
            {"default_wait": "5"},
            {"host": 123},
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                with tempfile.TemporaryDirectory() as td:
                    cfg = write_config(td, extra)
                    with self.assertRaises(SystemExit) as cm:
                        parse_and_validate_args(["--config", str(cfg)])
                    self.assertEqual(cm.exception.code, 1)

    def test_unknown_keys_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = write_config(td, {"future_key": 1})
            args, _, _, _ = parse_and_validate_args(["--config", str(cfg)])
            self.assertEqual(args.port, 8765)


if __name__ == "__main__":
    unittest.main()

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from reference_a import client_args, inspect_bundle, summarize


class ReferenceTests(unittest.TestCase):
    def test_video(self) -> None:
        self.assertEqual(client_args("127.0.0.1", 8080),
                         ["--inputs=false", "--audio=false", "--port", "8080", "127.0.0.1"])

    def test_lan(self) -> None:
        self.assertEqual(client_args("192.168.1.3", 8081),
                         ["--inputs=false", "--audio=true", "--port", "8081", "192.168.1.3"])

    def test_reject(self) -> None:
        for host in ("127.0.0.2", "0.0.0.0", "8.8.8.8", "example.com", "::1"):
            with self.assertRaises(ValueError):
                client_args(host, 8080)
        for port in (0, 65536):
            with self.assertRaises(ValueError):
                client_args("127.0.0.1", port)

    def test_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                inspect_bundle(root)
            (root / "kyber_config.toml").write_text(
                '[kycontroller]\nport=8090\n[kyavserver]\nbackend="txproto"\nsecret="sensitive"')
            for name in ("client.exe", "controller.exe", "kyavserver.exe"):
                (root / name).write_bytes(b"fixture")
            info = inspect_bundle(root)
            self.assertEqual(info["target_release"], "0.30.0")
            self.assertNotIn("operator_release", info)
            script = Path(__file__).with_name("reference_a.py")
            for flags in ([], ["--confirm-029"], ["--confirm-release", "0.29.0"]):
                result = subprocess.run([sys.executable, str(script), "video", tmp, *flags],
                                        capture_output=True, check=False)
                self.assertEqual(result.returncode, 2)
            self.assertEqual(info["local_config_port"], 8090)
            self.assertEqual(info["local_config_backend"], "txproto")
            self.assertNotIn("sensitive", str(info))

    def test_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.txt"
            path.write_text("\n".join(map(str, range(1, 21))))
            self.assertEqual(summarize(path), dict(matched=20, median_ms=10.5, p95_ms=19, max_ms=20))
            for invalid in ("", "nan", "-1", "inf"):
                path.write_text(invalid)
                with self.assertRaises(ValueError):
                    summarize(path)


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import unittest
import subprocess


class InstallerHttpsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.installer = (Path(__file__).resolve().parents[1] / "install.sh").read_text()

    def test_dashboard_https_paths_are_writable_inside_service_sandbox(self):
        self.assertIn("ProtectSystem=full", self.installer)
        self.assertIn(
            "ReadWritePaths=${APP_DIR} /var/lib/radio-metadata /etc/nginx /etc/letsencrypt /var/lib/letsencrypt /var/log/letsencrypt /var/cache/letsencrypt",
            self.installer,
        )
        self.assertIn(
            "install -d -m 755 /etc/letsencrypt /var/lib/letsencrypt /var/log/letsencrypt /var/cache/letsencrypt",
            self.installer,
        )

    def test_installer_shell_syntax(self):
        result = subprocess.run(["bash", "-n", str(Path(__file__).resolve().parents[1] / "install.sh")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_installer_does_not_prompt_for_or_run_certbot(self):
        self.assertNotIn("Configure free HTTPS with Let's Encrypt now?", self.installer)
        self.assertNotIn("read -r -p \"Domain name for Radio Metadata", self.installer)
        self.assertNotIn("read -r -p \"Email address for Let's Encrypt", self.installer)
        self.assertNotIn('certbot --nginx --non-interactive', self.installer)
        self.assertIn("Settings > Website domain & HTTPS", self.installer)


if __name__ == "__main__":
    unittest.main()

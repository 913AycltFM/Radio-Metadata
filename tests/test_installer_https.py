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

    def test_https_helper_escapes_the_app_systemd_mount_namespace(self):
        helper = self.installer.split("cat >/usr/local/sbin/radio-metadata-https <<'HTTPS_HELPER'", 1)[1]
        helper = helper.split("\nHTTPS_HELPER", 1)[0]
        self.assertIn('"systemd-run", "--wait", "--pipe", "--collect"', helper)
        self.assertIn('"--setenv=RADIO_METADATA_HTTPS_HOST_RUN=1"', helper)
        self.assertIn('"--property=ProtectSystem=no"', helper)
        self.assertIn('"--property=ProtectHome=no"', helper)
        self.assertIn('"--property=PrivateMounts=no"', helper)
        self.assertIn('"--property=ReadWritePaths=/etc/nginx /etc/letsencrypt /var/lib/letsencrypt /var/log/letsencrypt /var/cache/letsencrypt /opt/radio-metadata"', helper)
        self.assertIn('if os.environ.get("RADIO_METADATA_HTTPS_HOST_RUN") == "1":', helper)
        self.assertIn('"/usr/local/sbin/radio-metadata-https", *sys.argv[1:]', helper)

    def test_https_helper_reports_read_only_host_nginx_mount_before_writing(self):
        helper = self.installer.split("cat >/usr/local/sbin/radio-metadata-https <<'HTTPS_HELPER'", 1)[1]
        helper = helper.split("\nHTTPS_HELPER", 1)[0]
        self.assertIn("import tempfile", helper)
        self.assertIn('tempfile.mkstemp(prefix=".radio-metadata-write-test-"', helper)
        self.assertIn('["findmnt", "-T", str(NGINX_SITE.parent), "-no", "TARGET,FSTYPE,OPTIONS"]', helper)
        self.assertIn("The server's /etc/nginx filesystem is mounted read-only", helper)
        self.assertIn("This is a host or container storage setting", helper)
        self.assertLess(helper.index("radio-metadata-write-test-"), helper.index('env_file = APP_DIR / ".env"'))

    def test_https_helper_detects_unexpected_site_file_symlinks(self):
        helper = self.installer.split("cat >/usr/local/sbin/radio-metadata-https <<'HTTPS_HELPER'", 1)[1]
        helper = helper.split("\nHTTPS_HELPER", 1)[0]
        self.assertIn("if NGINX_SITE.is_symlink():", helper)
        self.assertIn("NGINX_SITE.resolve(strict=False)", helper)
        self.assertIn("will not write through an unexpected link", helper)
        self.assertLess(helper.index("if NGINX_SITE.is_symlink():"), helper.index("NGINX_SITE.write_text(config)"))

    def test_https_helper_reports_file_level_read_only_mount_on_write_failure(self):
        helper = self.installer.split("cat >/usr/local/sbin/radio-metadata-https <<'HTTPS_HELPER'", 1)[1]
        helper = helper.split("\nHTTPS_HELPER", 1)[0]
        self.assertIn('except OSError as exc:', helper)
        self.assertIn('["findmnt", "-T", str(NGINX_SITE), "-no", "TARGET,FSTYPE,OPTIONS"]', helper)
        self.assertIn("The Nginx site file itself is on a read-only mount or filesystem", helper)
        self.assertIn("file-level mount is writable", helper)
        self.assertLess(helper.index("except OSError as exc:", helper.index("NGINX_SITE.write_text(config)")), helper.index('if not NGINX_ENABLED.is_symlink():', helper.index("NGINX_SITE.write_text(config)")))

    def test_dashboard_updater_refreshes_https_helper_for_existing_installs(self):
        updater = self.installer.split("cat >/usr/local/sbin/radio-metadata-update <<'UPDATER'", 1)[1]
        updater = updater.split("\nUPDATER", 1)[0]
        self.assertIn('sed -n "/^cat >\\/usr\\/local\\/sbin\\/radio-metadata-https', updater)
        self.assertIn('chmod 750 /usr/local/sbin/radio-metadata-https', updater)
        self.assertIn('visudo -cf /etc/sudoers.d/radio-metadata-https', updater)

    def test_dashboard_updater_extraction_matches_actual_heredoc(self):
        updater = self.installer.split("cat >/usr/local/sbin/radio-metadata-update <<'UPDATER'", 1)[1]
        updater = updater.split("\nUPDATER", 1)[0]
        self.assertIn('HTTPS_MARKER="cat >/usr/local/sbin/radio-metadata-https', updater)
        self.assertIn(r'sed -n "/^cat >\/usr\/local\/sbin\/radio-metadata-https', updater)
        self.assertNotIn('HTTPS_MARKER="cat>/usr/local/sbin/radio-metadata-https', updater)

    def test_application_checkout_and_virtualenv_are_not_service_writable(self):
        self.assertIn('chown -R root:root "${APP_DIR}"', self.installer)
        self.assertIn('chmod -R u+rwX,go+rX,go-w "${APP_DIR}"', self.installer)
        self.assertIn('chown root:"${APP_USER}" "${APP_DIR}/.env"', self.installer)
        self.assertNotIn('chown -R "${APP_USER}:${APP_USER}" "${APP_DIR}"', self.installer)

    def test_dashboard_updater_disables_git_hooks_and_rejects_untrusted_local_history(self):
        updater = self.installer.split("cat >/usr/local/sbin/radio-metadata-update <<'UPDATER'", 1)[1]
        updater = updater.split("\nUPDATER", 1)[0]
        self.assertIn('GIT_CONFIG_NOSYSTEM=1', updater)
        self.assertIn('GIT_CONFIG_GLOBAL=/dev/null', updater)
        self.assertIn('core.hooksPath=/dev/null', updater)
        self.assertIn('core.fsmonitor=false', updater)
        self.assertIn('credential.helper=', updater)
        self.assertIn('systemctl stop radio-metadata', updater)
        self.assertIn('merge-base --is-ancestor "$OLD_COMMIT" origin/main', updater)
        self.assertIn('chown -R root:root "$APP_DIR"', updater)
        self.assertNotIn('chown -R "$APP_USER:$APP_USER" "$APP_DIR"', updater)

    def test_dashboard_updater_refreshes_its_own_root_helper(self):
        updater = self.installer.split("cat >/usr/local/sbin/radio-metadata-update <<'UPDATER'", 1)[1]
        updater = updater.split("\nUPDATER", 1)[0]
        self.assertIn('SELF_UPDATE_MARKER="cat >/usr/local/sbin/radio-metadata-update', updater)
        self.assertIn('mktemp /usr/local/sbin/radio-metadata-update.XXXXXX', updater)
        self.assertIn('chown root:root "$UPDATER_TMP"', updater)
        self.assertIn('chmod 750 "$UPDATER_TMP"', updater)
        self.assertIn('mv -f "$UPDATER_TMP" /usr/local/sbin/radio-metadata-update', updater)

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

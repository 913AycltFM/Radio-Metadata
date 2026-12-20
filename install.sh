#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/radio-metadata"
APP_USER="radiometa"
REPO_URL="https://github.com/913AycltFM/radio-metadata.git"
BRANCH="${1:-main}"

echo "Radio Metadata"
echo "BY 91.3 Ayclt FM"
echo

# HTTPS is configured later from Settings > Website domain & HTTPS; no terminal prompts are used.\n
if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with sudo: sudo bash install.sh [branch]"
  exit 1
fi

apt-get update
apt-get install -y git python3 python3-venv python3-pip sudo ffmpeg nginx

# Keep the service account's home outside the application checkout. Using
# --create-home inside APP_DIR makes Git clone fail because useradd populates
# the directory with shell startup files.
if ! id "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/radio-metadata --no-create-home --shell /usr/sbin/nologin "${APP_USER}"
fi

if [[ -d "${APP_DIR}/.git" ]]; then
  GIT=(git -c "safe.directory=${APP_DIR}" -C "${APP_DIR}")
  "${GIT[@]}" fetch origin
  "${GIT[@]}" checkout "${BRANCH}"
  "${GIT[@]}" pull --ff-only origin "${BRANCH}"
else
  install -d -o "${APP_USER}" -g "${APP_USER}" "${APP_DIR}"
  # Clean only the three standard files created by the previous broken
  # installer. Refuse to overwrite any other existing content.
  if [[ -n "$(find "${APP_DIR}" -mindepth 1 -maxdepth 1 ! -name .bash_logout ! -name .bashrc ! -name .profile -print -quit)" ]]; then
    echo "ERROR: ${APP_DIR} already contains files and is not a Git checkout. Inspect it before retrying."
    exit 1
  fi
  rm -f "${APP_DIR}/.bash_logout" "${APP_DIR}/.bashrc" "${APP_DIR}/.profile"
  git clone --branch "${BRANCH}" "${REPO_URL}" "${APP_DIR}"
fi

cd "${APP_DIR}"
if [[ ! -f .env ]]; then
  if [[ -f /var/lib/radio-metadata/app.env ]]; then
    cp /var/lib/radio-metadata/app.env .env
  else
    cp .env.example .env
  fi
fi

install -d -o "${APP_USER}" -g "${APP_USER}" /var/lib/radio-metadata
chown root:"${APP_USER}" .env
chmod 640 .env

# Pre-create Certbot state directories so systemd can expose only these
# paths as writable while ProtectSystem=full remains enabled.
install -d -m 755 /etc/letsencrypt /var/lib/letsencrypt /var/log/letsencrypt /var/cache/letsencrypt

# Public web traffic enters through Nginx on standard HTTP/HTTPS ports.
# Uvicorn remains private on loopback; HTTPS can be enabled below with Let's Encrypt.
if grep -q '^APP_HOST=' "$APP_DIR/.env"; then
  sed -i 's/^APP_HOST=.*/APP_HOST=127.0.0.1/' "$APP_DIR/.env"
else
  printf '\nAPP_HOST=127.0.0.1\n' >> "$APP_DIR/.env"
fi
APP_PORT_VALUE="$(awk -F= '$1 == "APP_PORT" {gsub(/[[:space:]]/, "", $2); print $2}' "$APP_DIR/.env" | tail -n1)"
APP_PORT_VALUE="${APP_PORT_VALUE:-8000}"
cat >/etc/nginx/sites-available/radio-metadata <<NGINX
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    client_max_body_size 10m;
    location / {
        proxy_pass http://127.0.0.1:$APP_PORT_VALUE;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
NGINX
ln -sfn /etc/nginx/sites-available/radio-metadata /etc/nginx/sites-enabled/radio-metadata
# Disable only the stock Nginx welcome-site link; preserve its configuration file.
if [[ -L /etc/nginx/sites-enabled/default ]]; then
  rm -f /etc/nginx/sites-enabled/default
fi
nginx -t
systemctl enable --now nginx

python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

cat >/etc/systemd/system/radio-metadata.service <<EOF
[Unit]
Description=Radio Metadata
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${APP_USER}
Group=${APP_USER}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${APP_DIR}/.env
ExecStart=/bin/sh -c 'exec ${APP_DIR}/.venv/bin/uvicorn app.main:app --host "\$APP_HOST" --port "\$APP_PORT"'
Restart=on-failure
RestartSec=5
NoNewPrivileges=false
PrivateTmp=true
ProtectSystem=full
ProtectHome=true
# The dashboard invokes a narrowly scoped root helper for Certbot/Nginx.
# These are the only additional system paths the app service needs writable.
ReadWritePaths=${APP_DIR} /var/lib/radio-metadata /etc/nginx /etc/letsencrypt /var/lib/letsencrypt /var/log/letsencrypt /var/cache/letsencrypt

[Install]
WantedBy=multi-user.target
EOF

# Keep application code, Git metadata, and the virtual environment root-owned.
# The service account receives read/execute access only; mutable state lives in
# /var/lib/radio-metadata and the environment file is group-readable only.
chown -R root:root "${APP_DIR}"
chmod -R u+rwX,go+rX,go-w "${APP_DIR}"
chown root:"${APP_USER}" "${APP_DIR}/.env"
chmod 640 "${APP_DIR}/.env"

# Install a root-owned updater with a narrowly scoped sudo permission.
cat >/usr/local/sbin/radio-metadata-update <<'UPDATER'
#!/usr/bin/env bash
set -Eeuo pipefail
APP_DIR="/opt/radio-metadata"
APP_USER="radiometa"
STATUS="/var/lib/radio-metadata/update-status.json"
LOG="/var/log/radio-metadata-update.log"

if [[ "${EUID}" -ne 0 ]]; then
  echo "This updater must run as root." >&2
  exit 1
fi

# Run outside the application service cgroup so the updater survives restarts.
if [[ "${RADIO_METADATA_UPDATE_WORKER:-0}" != "1" ]]; then
  systemd-run --unit=radio-metadata-update --collect --property=Type=oneshot /usr/bin/env RADIO_METADATA_UPDATE_WORKER=1 /usr/local/sbin/radio-metadata-update
  exit 0
fi

exec >>"$LOG" 2>&1
echo "===== Radio Metadata update started $(date -u +%Y-%m-%dT%H:%M:%SZ) ====="

write_status() {
  local state="$1" message="$2" tmp
  tmp="$(mktemp "${STATUS}.XXXXXX")"
  printf '{"state":"%s","message":"%s","updated_at":"%s"}\n' "$state" "$message" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >"$tmp"
  chmod 644 "$tmp"
  chown root:"$APP_USER" "$tmp"
  mv -f "$tmp" "$STATUS"
}

# Ignore system/global Git configuration and disable hooks, fsmonitor, and
# credential helpers. The service-owned checkout is converted to root-owned
# before any fetch/merge operation.
GIT=(env GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git -c "safe.directory=$APP_DIR" -c core.hooksPath=/dev/null -c core.fsmonitor=false -c credential.helper= -C "$APP_DIR")
OLD_COMMIT=""
APP_PORT="$(awk -F= '$1 == "APP_PORT" {gsub(/[[:space:]]/, "", $2); print $2}' "$APP_DIR/.env" | tail -n1)"
APP_PORT="${APP_PORT:-8000}"

http_check() {
  "$APP_DIR/.venv/bin/python" -c 'import sys, urllib.request; r=urllib.request.urlopen(sys.argv[1], timeout=5); sys.exit(0 if r.status == 200 else 1)' "http://127.0.0.1:${APP_PORT}/login"
}

rollback() {
  local code=$?
  trap - ERR
  echo "ERROR: updater failed with exit code $code; attempting rollback."
  if [[ -n "$OLD_COMMIT" ]]; then
    "${GIT[@]}" reset --hard "$OLD_COMMIT" || true
    "$APP_DIR/.venv/bin/pip" install --retries 3 --timeout 30 -r "$APP_DIR/requirements.txt" || true
    "$APP_DIR/.venv/bin/python" -m compileall -q "$APP_DIR/app" || true
    systemctl restart radio-metadata || true
    for attempt in $(seq 1 30); do
      if systemctl is-active --quiet radio-metadata && http_check; then
        echo "Rollback restored the previous application and the login page is responding."
        break
      fi
      sleep 2
    done
  fi
  write_status failed "Update failed. Previous version rollback was attempted; see /var/log/radio-metadata-update.log."
  exit "$code"
}

if [[ ! -d "$APP_DIR/.git" ]]; then
  echo "ERROR: Git repository not found at $APP_DIR"
  exit 1
fi
REMOTE="$("${GIT[@]}" remote get-url origin)"
if [[ "$REMOTE" != "https://github.com/913AycltFM/radio-metadata.git" ]]; then
  echo "ERROR: unexpected Git remote: $REMOTE"
  exit 1
fi

# Never overwrite or reset operator changes. Require a clean checkout first.
if [[ -n "$("${GIT[@]}" status --porcelain)" ]]; then
  echo "ERROR: local changes detected in $APP_DIR; refusing to update."
  write_status failed "Update not started because local repository changes must be reviewed first."
  exit 1
fi

OLD_COMMIT="$("${GIT[@]}" rev-parse HEAD)"
trap rollback ERR
write_status running "Stopping the application and securing the update checkout."

# Stop the service before changing ownership so it cannot race the updater.
systemctl stop radio-metadata
chown -R root:root "$APP_DIR"
chmod -R u+rwX,go+rX,go-w "$APP_DIR"
chown root:"$APP_USER" "$APP_DIR/.env"
chmod 640 "$APP_DIR/.env"
if [[ -n "$("${GIT[@]}" status --porcelain)" ]]; then
  echo "ERROR: local changes appeared while stopping the service; refusing to update."
  false
fi
write_status running "Downloading the latest Radio Metadata update."

FETCH_OK=0
for attempt in 1 2 3; do
  echo "GitHub download attempt $attempt of 3"
  if timeout 120 "${GIT[@]}" fetch --prune origin main; then
    FETCH_OK=1
    break
  fi
  if [[ "$attempt" -lt 3 ]]; then sleep "$((attempt * 5))"; fi
done
if [[ "$FETCH_OK" -ne 1 ]]; then
  echo "ERROR: GitHub download failed after 3 attempts."
  false
fi

# Only accept a remote main history that contains the exact installed commit.
# This rejects local commits that were created inside the old writable checkout.
if ! "${GIT[@]}" merge-base --is-ancestor "$OLD_COMMIT" origin/main; then
  echo "ERROR: installed HEAD is not an ancestor of origin/main; refusing untrusted local history."
  false
fi
"${GIT[@]}" merge --ff-only origin/main
chown -R root:root "$APP_DIR"
chmod -R u+rwX,go+rX,go-w "$APP_DIR"
chown root:"$APP_USER" "$APP_DIR/.env"
chmod 640 "$APP_DIR/.env"

# Ensure the Certbot paths exist before the refreshed HTTPS helper starts a
# transient systemd service with these paths in ReadWritePaths. Missing paths
# make systemd fail mount-namespace setup with status 226/NAMESPACE.
install -d -m 755 /etc/letsencrypt /var/lib/letsencrypt /var/log/letsencrypt /var/cache/letsencrypt

# Refresh the privileged HTTPS helper as part of the normal dashboard updater.
# Existing installations must receive this helper fix without rerunning the
# installer or asking the operator to use terminal commands.
HTTPS_MARKER="cat >/usr/local/sbin/radio-metadata-https <<'HTTPS_HELPER'"
if ! grep -Fq "$HTTPS_MARKER" "$APP_DIR/install.sh"; then
  echo "ERROR: HTTPS helper source is missing from the updated installer."
  false
fi
sed -n "/^cat >\/usr\/local\/sbin\/radio-metadata-https <<'HTTPS_HELPER'$/,/^HTTPS_HELPER$/p" "$APP_DIR/install.sh" | sed '1d;$d' >/usr/local/sbin/radio-metadata-https
chown root:root /usr/local/sbin/radio-metadata-https
chmod 750 /usr/local/sbin/radio-metadata-https
printf '%s\n' 'radiometa ALL=(root) NOPASSWD: /usr/local/sbin/radio-metadata-https *' >/etc/sudoers.d/radio-metadata-https
chmod 440 /etc/sudoers.d/radio-metadata-https
visudo -cf /etc/sudoers.d/radio-metadata-https

# Refresh the root-owned updater itself for subsequent dashboard updates.
SELF_UPDATE_MARKER="cat >/usr/local/sbin/radio-metadata-update <<'UPDATER'"
if ! grep -Fq "$SELF_UPDATE_MARKER" "$APP_DIR/install.sh"; then
  echo "ERROR: updater source is missing from the updated installer."
  false
fi
REFRESH_TMP="$(mktemp /usr/local/sbin/radio-metadata-update.XXXXXX)"
sed -n "/^cat >\\/usr\\/local\\/sbin\\/radio-metadata-update <<'UPDATER'$/,/^UPDATER$/p" "$APP_DIR/install.sh" | sed '1d;$d' >"$REFRESH_TMP"
if [[ ! -s "$REFRESH_TMP" ]]; then
  rm -f "$REFRESH_TMP"
  echo "ERROR: could not extract the refreshed updater."
  false
fi
chown root:root "$REFRESH_TMP"
chmod 750 "$REFRESH_TMP"
mv -f "$REFRESH_TMP" /usr/local/sbin/radio-metadata-update

PIP_OK=0
for attempt in 1 2 3; do
  echo "Dependency installation attempt $attempt of 3"
  if timeout 240 "$APP_DIR/.venv/bin/pip" install --retries 3 --timeout 30 -r "$APP_DIR/requirements.txt"; then
    PIP_OK=1
    break
  fi
  if [[ "$attempt" -lt 3 ]]; then sleep "$((attempt * 5))"; fi
done
if [[ "$PIP_OK" -ne 1 ]]; then
  echo "ERROR: dependency installation failed after 3 attempts."
  false
fi

echo "Checking Python syntax."
"$APP_DIR/.venv/bin/python" -m compileall -q "$APP_DIR/app"
"$APP_DIR/.venv/bin/python" -m pip check

echo "Restarting Radio Metadata."
systemctl restart radio-metadata
for attempt in $(seq 1 30); do
  if systemctl is-active --quiet radio-metadata && http_check; then
    write_status success "Radio Metadata was updated and the login page passed its HTTP health check."
    trap - ERR
    echo "===== Radio Metadata update completed successfully $(date -u +%Y-%m-%dT%H:%M:%SZ) ====="
    exit 0
  fi
  sleep 2
done

echo "ERROR: Radio Metadata did not pass its service and login-page health checks."
false
UPDATER
chown root:root /usr/local/sbin/radio-metadata-update
chmod 750 /usr/local/sbin/radio-metadata-update
printf '%s\n' 'radiometa ALL=(root) NOPASSWD: /usr/local/sbin/radio-metadata-update' >/etc/sudoers.d/radio-metadata-update
chmod 440 /etc/sudoers.d/radio-metadata-update
visudo -cf /etc/sudoers.d/radio-metadata-update
# Install the restricted Let's Encrypt manager used by the Settings page.
cat >/usr/local/sbin/radio-metadata-https <<'HTTPS_HELPER'
#!/usr/bin/env python3
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import sys
from pathlib import Path

APP_DIR = Path("/opt/radio-metadata")
NGINX_SITE = Path("/etc/nginx/sites-available/radio-metadata")
NGINX_ENABLED = Path("/etc/nginx/sites-enabled/radio-metadata")
DOMAIN_RE = re.compile(r"(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
def emit(ok, message, **extra):
    print(json.dumps({"success": ok, "message": message, **extra}))
def run(args, timeout=180):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
def valid_domain(value):
    return bool(DOMAIN_RE.fullmatch(value)) and not value.endswith(".")
def run_in_host_namespace():
    # The dashboard runs inside a systemd ProtectSystem sandbox. sudo does not
    # escape that mount namespace, so delegate privileged filesystem work to
    # a transient system service in the host namespace.
    if os.environ.get("RADIO_METADATA_HTTPS_HOST_RUN") == "1":
        return None
    command = [
        "systemd-run", "--wait", "--pipe", "--collect",
        "--unit=radio-metadata-https-" + str(os.getpid()),
        "--setenv=RADIO_METADATA_HTTPS_HOST_RUN=1",
        "--property=ProtectSystem=no",
        "--property=ProtectHome=no",
        "--property=PrivateMounts=no",
        "--property=ReadWritePaths=/etc/nginx /etc/letsencrypt /var/lib/letsencrypt /var/log/letsencrypt /var/cache/letsencrypt /opt/radio-metadata",
        "/usr/local/sbin/radio-metadata-https", *sys.argv[1:],
    ]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=720, check=False)
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)
    return result.returncode
def main():
    host_result = run_in_host_namespace()
    if host_result is not None:
        return host_result
    if os.geteuid() != 0:
        emit(False, "This HTTPS helper must run as root.")
        return 1
    if len(sys.argv) < 3:
        emit(False, "Usage: radio-metadata-https enable DOMAIN EMAIL | status DOMAIN")
        return 2
    action, domain = sys.argv[1], sys.argv[2].strip().lower().rstrip(".")
    if not valid_domain(domain):
        emit(False, "Enter a valid public domain name.")
        return 2
    if action == "status":
        cert = Path("/etc/letsencrypt/live") / domain / "fullchain.pem"
        if not cert.is_file():
            emit(True, "No certificate has been issued for this domain yet.", configured=False, domain=domain)
            return 0
        match = run(["openssl", "x509", "-in", str(cert), "-noout", "-checkhost", domain], timeout=15)
        expiry_result = run(["openssl", "x509", "-in", str(cert), "-noout", "-enddate"], timeout=15)
        expiry = expiry_result.stdout.strip().removeprefix("notAfter=") if expiry_result.returncode == 0 else ""
        valid_now = run(["openssl", "x509", "-in", str(cert), "-noout", "-checkend", "0"], timeout=15)
        site_text = NGINX_SITE.read_text(errors="replace") if NGINX_SITE.is_file() else ""
        server_name_ok = any(re.search(r"\b" + re.escape(domain) + r"\s*;", line) for line in site_text.splitlines() if line.strip().startswith("server_name "))
        tls_listener_ok = bool(re.search(r"listen\s+443\s+ssl", site_text))
        timer = run(["systemctl", "is-active", "certbot.timer"], timeout=10)
        timer_state = timer.stdout.strip() or "unknown"
        configured = match.returncode == 0 and valid_now.returncode == 0 and server_name_ok and tls_listener_ok
        if configured:
            message = "A valid certificate matches this domain and the Radio Metadata Nginx site is configured."
        elif match.returncode != 0 or valid_now.returncode != 0:
            message = "A certificate exists, but it is expired or does not match this domain."
        else:
            message = "A matching certificate exists, but the Radio Metadata Nginx site is not configured for this domain."
        emit(True, message, configured=configured, certificate_matches=match.returncode == 0, nginx_domain_configured=server_name_ok, tls_listener_configured=tls_listener_ok, domain=domain, expiry=expiry, renewal_timer=timer_state, url="https://" + domain if configured else "")
        return 0
    if action != "enable" or len(sys.argv) != 4:
        emit(False, "Unsupported HTTPS operation.")
        return 2
    email = sys.argv[3].strip()
    if len(email) > 254 or not EMAIL_RE.fullmatch(email):
        emit(False, "Enter a valid email address.")
        return 2
    try:
        socket.getaddrinfo(domain, 80, type=socket.SOCK_STREAM)
    except socket.gaierror:
        emit(False, "The domain does not resolve in public DNS yet. Point its A/AAAA record to this server and try again.")
        return 1
    if not shutil.which("apt-get"):
        emit(False, "Automatic dependency installation currently supports Ubuntu/Debian with apt-get.")
        return 1
    deps = run(["apt-get", "update"], timeout=180)
    if deps.returncode:
        emit(False, "Could not update package lists. Check apt and server connectivity.")
        return 1
    deps = run(["apt-get", "install", "-y", "nginx", "certbot", "python3-certbot-nginx"], timeout=240)
    if deps.returncode:
        emit(False, "Could not install Nginx and Certbot. Check the server package manager.")
        return 1
    # Do not follow an unexpected symlink at the managed site-file path.
    # The directory probe alone cannot detect a symlink whose target lives on
    # a different, read-only mount; write_text() would follow that target.
    if NGINX_SITE.is_symlink():
        target = NGINX_SITE.resolve(strict=False)
        mount = run(["findmnt", "-T", str(target.parent), "-no", "TARGET,FSTYPE,OPTIONS"], timeout=10)
        mount_details = mount.stdout.strip() or "mount details unavailable"
        emit(False, "The Radio Metadata Nginx site path is a symbolic link to " + str(target) + ". The helper will not write through an unexpected link. Check that link and its target, then retry. Target mount: " + mount_details)
        return 1
    # Test the actual Nginx configuration directory before changing app or
    # web-server settings. A read-only host/container mount cannot be fixed by
    # sudo or by changing this service's systemd sandbox.
    try:
        probe_fd, probe_name = tempfile.mkstemp(prefix=".radio-metadata-write-test-", dir=str(NGINX_SITE.parent))
        os.close(probe_fd)
        os.unlink(probe_name)
    except OSError as exc:
        mount = run(["findmnt", "-T", str(NGINX_SITE.parent), "-no", "TARGET,FSTYPE,OPTIONS"], timeout=10)
        mount_details = mount.stdout.strip() or "mount details unavailable"
        if getattr(exc, "errno", None) == 30 or ",ro" in mount_details or mount_details.endswith(" ro"):
            emit(False, "The server's /etc/nginx filesystem is mounted read-only, so Radio Metadata cannot create its Nginx site configuration. This is a host or container storage setting, not a DNS or certificate problem. Make /etc/nginx writable for this server, then retry. Mount: " + mount_details)
        else:
            emit(False, "Radio Metadata cannot write to the Nginx configuration directory. Check the server's filesystem permissions and mount settings. Details: " + str(exc)[:200] + ". Mount: " + mount_details)
        return 1
    env_file = APP_DIR / ".env"
    port = "8000"
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            if line.startswith("APP_PORT="):
                candidate = line.split("=", 1)[1].strip()
                if candidate.isdigit() and 1 <= int(candidate) <= 65535:
                    port = candidate
    if env_file.is_file():
        lines = [line for line in env_file.read_text().splitlines() if not line.startswith("APP_HOST=")]
        lines.append("APP_HOST=127.0.0.1")
        env_file.write_text("\n".join(lines) + "\n")
    config = f"""server {{
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    client_max_body_size 10m;
    location / {{
        proxy_pass http://127.0.0.1:{port};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }}
}}
server {{
    listen 80;
    listen [::]:80;
    server_name {domain};
    client_max_body_size 10m;
    location / {{
        proxy_pass http://127.0.0.1:{port};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }}
}}
"""
    NGINX_ENABLED.parent.mkdir(parents=True, exist_ok=True)
    if NGINX_ENABLED.exists() and not NGINX_ENABLED.is_symlink():
        emit(False, "A regular Nginx site file already exists at the Radio Metadata site path; refusing to replace it.")
        return 1
    if NGINX_ENABLED.is_symlink() and NGINX_ENABLED.resolve() != NGINX_SITE:
        emit(False, "The enabled Radio Metadata Nginx link points to a different site; refusing to replace it.")
        return 1
    try:
        NGINX_SITE.write_text(config)
    except OSError as exc:
        mount = run(["findmnt", "-T", str(NGINX_SITE), "-no", "TARGET,FSTYPE,OPTIONS"], timeout=10)
        mount_details = mount.stdout.strip() or "mount details unavailable"
        if getattr(exc, "errno", None) == 30 or ",ro" in mount_details or mount_details.endswith(" ro"):
            emit(False, "The Nginx site file itself is on a read-only mount or filesystem, even though its parent directory passed the write test. Radio Metadata cannot replace /etc/nginx/sites-available/radio-metadata until that file-level mount is writable. This is a host or container storage setting, not a DNS or certificate problem. Mount: " + mount_details)
        else:
            emit(False, "Radio Metadata could not write its Nginx site configuration. Check the file and mount permissions. Details: " + str(exc)[:200] + ". Mount: " + mount_details)
        return 1
    if not NGINX_ENABLED.is_symlink():
        NGINX_ENABLED.symlink_to(NGINX_SITE)
    test = run(["nginx", "-t"], timeout=20)
    if test.returncode:
        emit(False, "Nginx configuration test failed. Existing site files were not removed.")
        return 1
    run(["systemctl", "enable", "--now", "nginx"], timeout=30)
    run(["systemctl", "restart", "radio-metadata"], timeout=30)
    issue = run(["certbot", "--nginx", "--non-interactive", "--agree-tos", "--redirect", "--email", email, "-d", domain], timeout=240)
    if issue.returncode:
        emit(False, "Certificate issuance failed. Confirm DNS points to this server and inbound ports 80 and 443 are reachable; if using a DNS proxy, temporarily set the record to DNS-only.")
        return 1
    run(["systemctl", "enable", "--now", "certbot.timer"], timeout=20)
    hook = Path("/etc/letsencrypt/renewal-hooks/deploy/reload-nginx")
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\nsystemctl reload nginx\n")
    hook.chmod(0o755)
    emit(True, "HTTPS is enabled and automatic certificate renewal is configured.", configured=True, domain=domain, url="https://" + domain)
    return 0
if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.TimeoutExpired:
        emit(False, "A server command timed out. Check system logs and retry.")
        sys.exit(1)
    except Exception as exc:
        emit(False, "HTTPS setup failed: " + str(exc)[:400])
        sys.exit(1)
HTTPS_HELPER
chown root:root /usr/local/sbin/radio-metadata-https
chmod 750 /usr/local/sbin/radio-metadata-https
printf '%s\n' 'radiometa ALL=(root) NOPASSWD: /usr/local/sbin/radio-metadata-https *' >/etc/sudoers.d/radio-metadata-https
chmod 440 /etc/sudoers.d/radio-metadata-https
visudo -cf /etc/sudoers.d/radio-metadata-https

chown "${APP_USER}:${APP_USER}" /var/lib/radio-metadata
chmod 750 /var/lib/radio-metadata

systemctl daemon-reload
systemctl enable --now radio-metadata

# Domain and free HTTPS certificate setup are managed in the web dashboard.
# The installer intentionally does not ask for a domain/email or run Certbot.
echo
echo "Radio Metadata installed."
echo "BY 91.3 Ayclt FM"
echo "URL:    http://<server-ip> (port 80)"
echo "HTTPS:  Configure your domain and free certificate in Settings > Website domain & HTTPS."

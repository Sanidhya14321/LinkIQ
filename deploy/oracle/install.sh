#!/usr/bin/env bash
# Run once as root on the existing Oracle demo host after reviewing these files.
set -euo pipefail
cd "$(dirname "$0")"
test "$(id -u)" -eq 0
test -x /opt/linkiq/bin/uv
test -x /opt/linkiq/.venv/bin/python
test -f /etc/systemd/system/linkiq.service
test -d /var/lib/linkiq
if ! id linkiq-build >/dev/null 2>&1; then
  useradd --system --user-group --home-dir /opt/linkiq-builds --no-create-home --shell /sbin/nologin linkiq-build
fi
install -d -o linkiq-build -g linkiq-build -m 0755 /opt/linkiq-builds
install -d -m 0700 /var/lib/linkiq-delivery
install -d -m 0755 /usr/local/libexec /etc/systemd/system/linkiq.service.d
if ! test -L /opt/linkiq-current; then
  ln -sT /opt/linkiq /opt/linkiq-current
fi
install -o root -g root -m 0644 deliver.py /usr/local/libexec/linkiq-deliver.py
install -o root -g root -m 0644 release.conf /etc/systemd/system/linkiq.service.d/release.conf
install -o root -g root -m 0644 linkiq-deploy.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemd-analyze verify linkiq-deploy.service linkiq-deploy.timer linkiq.service
systemctl enable --now linkiq-deploy.timer

# Oracle deployment

This is the release setup for the public LinkIQ demo on Oracle Linux. A pull request runs checks only.
After a push to `main`, the VM checks GitHub every three minutes. Only the latest commit on `main` with a
successful **LinkIQ CI** push run in `Sanidhya14321/LinkIQ` is eligible. The updater rechecks the branch
after the build. An older commit or a failed test leaves the current release running.

The **Deploy to Oracle** workflow checks the public homepage and compares `/static/release.json` with
the tested SHA over HTTPS. It skips superseded revisions. Set the repository Actions variable
`LINKIQ_PUBLIC_URL` to the HTTPS origin without a trailing slash. Clearing this variable stops the
public check only. Pause the timer to stop deployments.

## Host setup

The host already runs `linkiq.service` as `linkiq` on loopback port 8300 behind `linkiq-proxy`. It has
Python 3.12 at `/opt/linkiq/.venv/bin/python` and uv at `/opt/linkiq/bin/uv`. Keep this original tree.
The application uses `/var/lib/linkiq` and the existing systemd environment files under `/etc/linkiq`.
The GitHub API and source archive must be publicly readable. No SSH credentials are sent to GitHub.

Review the installer and updater. Copy this folder to the VM and run `sudo bash install.sh` there.
This installs a non-login build user, an app service override and the timer. The original app stays
active until the first approved release. The updater is installed separately from the app. Reinstall
it manually after reviewing changes to the host scripts. Keep the workflow name, path and branch
in sync with `deliver.py`.

Each build uses an isolated virtual environment, the locked production dependencies and a disposable
state folder to test imports. The public-demo notice and revision file are added only to the built copy.
The service briefly restarts when the release symlink changes. The proxy, accounts and model settings
stay in place. After a successful switch, the updater keeps the previous build for recovery.

## Checks and recovery

```sh
systemctl list-timers linkiq-deploy.timer
sudo journalctl -u linkiq-deploy.service -n 40 --no-pager
readlink -f /opt/linkiq-current
curl -fsS http://127.0.0.1:8300/static/release.json
```

If the restart or local HTTP check fails, the updater restores the previous code and records the failed
SHA so it will wait for a fix. A failed public check in Actions can also mean a proxy or DNS issue.
Check the VM logs before retrying. A successful CI run for a newer push will automatically be considered.

To pause releases and roll back a healthy but unwanted version, stop the timer, wait for the running
service to finish and verify the previous path before switching.

```sh
sudo systemctl stop linkiq-deploy.timer
systemctl is-active linkiq-deploy.service
sudo cat /var/lib/linkiq-delivery/previous
# After confirming the updater is idle and the previous path is correct
previous=$(sudo cat /var/lib/linkiq-delivery/previous)
sudo test -x "$previous/.venv/bin/python" &&
  sudo ln -sT "$previous" /opt/linkiq-rollback &&
  sudo mv -Tf /opt/linkiq-rollback /opt/linkiq-current &&
  sudo systemctl restart linkiq.service
```

Use `sudo systemctl start linkiq-deploy.timer` after the fix lands. The next check may update the app.
For a transient failure, clear only the rejected commit marker at `/var/lib/linkiq-delivery/rejected`
after resolving the cause. The updater saves a consistent pre-switch SQLite backup at
`/var/lib/linkiq-delivery/before.db`. It rolls back application files only. Automatic database restoration
could lose new records. Keep schema changes backward compatible and take a separate full state backup
before any destructive migration.

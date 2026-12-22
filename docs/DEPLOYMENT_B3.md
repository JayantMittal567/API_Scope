# ApiScope cloud deployment runbook

This runbook prepares the existing Ubuntu VM deployment. It does not perform
live infrastructure changes. Replace angle-bracket placeholders before use.
The backend stays private on VM loopback; terminate HTTPS at the trusted reverse
proxy. Public execution stays disabled until container egress filtering is
installed and independently verified.

## Configuration and frontend contract

Copy `.env.production.example` to `.env.production` on the VM and set a random
`APISCOPE_CSRF_SECRET` and `APISCOPE_CLOUD_ADMIN_TOKEN` (32+ characters). Keep
`APISCOPE_CLOUD_PUBLIC_EXECUTION_ENABLED=false`. `APISCOPE_MODE=cloud`, absolute
`APISCOPE_DATA_ROOT`, one worker, and the mounted volume are set by
`compose.production.yaml`. `APISCOPE_TRUSTED_FRONTEND_ORIGIN` accepts one exact
HTTPS browser origin; `APISCOPE_SESSION_TTL_SECONDS` controls session life from
300 to 86400 seconds. Cloud cookies are always Secure, HttpOnly and
SameSite=Strict. `APISCOPE_HOST_PORT` selects the host port, bound only to
`127.0.0.1`. `GEMINI_API_KEY` is optional and server-only. Compose limits the
container to 640 MiB, one CPU and 128 processes.

The API has no credentialed cross-origin CORS configuration. Serve browser API
requests through a Vercel rewrite/proxy to the backend, preserving cookies,
`Origin`, and `X-CSRF-Token`; configure the exact browser origin in
`APISCOPE_TRUSTED_FRONTEND_ORIGIN`. The backend does not trust forwarded headers.
The configured origin is compared exactly and must be HTTPS; malformed origins
and other origins fail with `403 csrf_invalid`. The browser must send the
session-bound `X-CSRF-Token` on every mutation. This does not permit a
cross-origin browser session without an origin header allowlisted at startup.
Browser login obtains the session cookie;
`GET /api/auth/me` returns the session-bound CSRF token. Send it on every
state-changing request. Agent traffic connects directly to backend HTTPS using
the existing bearer protocol. Do not put backend secrets in Vercel build vars.

## Deploy and rollback (PowerShell from Windows)

1. `ssh <VM_USER>@<VM_PUBLIC_IP>`; inspect `docker ps`, `docker compose ls`,
   `sudo ufw status`, `sudo ss -lntp`, and current deployment files.
2. Before upgrade, run the consistent backup command below. Store the backup
   outside the VM or on protected persistent storage.
3. Fetch the accepted release on the VM: `git fetch <REPOSITORY> <RELEASE_REF>`
   then check out that ref in the deployment checkout. Do not use an unreviewed
   branch or move the live checkout before backup.
4. Create `.env.production` from the example; use `umask 077`, random secrets,
   and `chmod 600`. Keep it outside source control.
5. Ensure Docker volume `apiscope_data` persists across container recreation:
   `docker volume inspect <COMPOSE_PROJECT>_apiscope_data`. For a host bind
   volume, create the directory and grant UID/GID 10001 write access.
6. Configure the existing trusted HTTPS reverse proxy for `<BACKEND_DOMAIN>`
   to `127.0.0.1:<APISCOPE_HOST_PORT>`, with HTTP redirected to HTTPS and
   no direct public application port.
7. Compose puts ApiScope on the dedicated Docker bridge `apiscope0`. Review
   `scripts/install_docker_egress_guard.sh`; it owns only nftables table
   `inet apiscope_egress` and matches only that bridge. It adds an `input` hook
   that rejects new container-to-host traffic (including host services), with
   established/related return traffic first and optional exact DNS resolver
   address exceptions on UDP/TCP 53. Its `forward` hook preserves established
   flows, rejects traffic to loopback, private/shared, link-local, reserved
   IPv4/IPv6, metadata (`169.254.169.254`) and Azure WireServer
   (`168.63.129.16`), and permits other public destinations. The VM's exact
   public IPv4/IPv6 may also be supplied to block container hairpin access.
   Host-originated traffic,
   inbound SSH, the host reverse proxy, and Docker's embedded DNS remain outside
   the guard. Configure only exact upstream DNS addresses if the container
   must contact one directly; no subnet exceptions are supported.

   Save existing rules for audit (the installer never modifies them):
   `sudo nft list ruleset > /root/nft-before-apiscope.txt`. Install and persist
   using `sudo env APISCOPE_DOCKER_BRIDGE=apiscope0 APISCOPE_VM_PUBLIC_IPV4=<VM_PUBLIC_IPV4> sh scripts/install_docker_egress_guard.sh install`.
   Optional exact DNS values are `APISCOPE_DNS_IPV4` and `APISCOPE_DNS_IPV6`.
   Installation validates a complete replacement batch with `nft -c -f` before
   applying that batch atomically; it deletes/recreates only its own table and
   never flushes nftables, UFW, or Docker rules. It installs/enables
   `apiscope-egress-guard.service`, ordered `After=network-pre.target` and
   `Before=docker.service`, so rules exist before Docker auto-starts containers
   at boot. Re-running install updates its service/config and atomically
   reapplies the owned table.

   Verify `systemctl is-enabled --quiet apiscope-egress-guard.service`,
   `systemctl show apiscope-egress-guard.service -p Before -p After`,
   `sudo nft list table inet apiscope_egress`, and the table counters. From a
   disposable container attached to `apiscope`, test that container-to-host
   service access, WireServer, metadata, private IPv4/IPv6 and unapproved DNS
   fail; test configured DNS, established return traffic, and an approved
   public HTTPS connection succeed. In this development environment, the
   nftables table was applied inside a disposable Linux Docker bridge endpoint
   (`--cap-add NET_ADMIN`): a new TCP connection to the endpoint was blocked,
   an already-established TCP flow completed after rule installation, and an
   exact configured UDP/53 exception passed. This exercised the endpoint input
   hook. The separate `forward` hook passed nft syntax validation but its
   host-side forwarding behavior, Azure interfaces, metadata and WireServer
   reachability still need packet tests on the deployment VM. Syntax validation
   (`nft -c`) alone is not packet filtering verification. Record actual
   forwarded and host-input packet tests on the VM before public execution.
   Roll back only this service/table with
   `sudo systemctl disable --now apiscope-egress-guard.service`, then remove
   `/etc/systemd/system/apiscope-egress-guard.service`,
   `/etc/apiscope/egress-guard.env`, and `/usr/local/sbin/apiscope-egress-guard`
   and run `sudo systemctl daemon-reload`. The service stop removes only its
   owned table. Do not enable public execution until packet tests pass on the
   VM.
8. Build/start: `docker compose --env-file .env.production -f compose.production.yaml up -d --build`.
   `docker compose -f compose.production.yaml ps` must show healthy.
9. Check logs with `docker compose -f compose.production.yaml logs --tail 100`
   and redact before sharing. Verify `https://<BACKEND_DOMAIN>/healthz`, account
   registration/login, cross-user project 404 isolation, and CSRF rejection for
   missing/invalid tokens and untrusted origins. Pair an agent and run only an
   explicitly authorized controlled target.
10. Check `docker stats`, `docker system df`, and `df -h`. Confirm SQLite and
    project data remain after `docker compose ... down` then `up -d`.
11. Roll back by restoring the prior image/ref and restarting the prior compose
    configuration. Restore data only into an isolated test root first. Never
    enable public execution until egress protection is verified.

## Consistent backup and isolated restore

Stop the application for a consistent whole-workspace snapshot. The helper uses
SQLite's online backup API for `cloud.db` and every project `*.sqlite`, then
integrity-checks each copy; workspace files are copied with the app stopped.
Symlinks are rejected and SQLite journal/WAL sidecars are never copied. The
short-lived helper mounts the volume read/write for SQLite WAL access and writes
the backup as root to the protected destination; the application remains
non-root.

```sh
docker compose --env-file .env.production -f compose.production.yaml stop dashboard
docker run --rm --user 0:0 -v <COMPOSE_PROJECT>_apiscope_data:/data \
  -v <BACKUP_DIRECTORY>:/backup apiscope:production \
  python /app/scripts/backup_cloud.py /data /backup
docker compose --env-file .env.production -f compose.production.yaml start dashboard
```

Protect backup permissions and encrypt off-host copies. Retain backups according
to the owner's policy; do not delete automatically. For restore verification,
copy one timestamped directory to an isolated root using
`python /app/scripts/restore_cloud.py <BACKUP> <NEW_DESTINATION>`, then open the restored project via a temporary
cloud instance bound only to loopback with separate credentials. Verify project
specification/profile/suite files and history, then discard the isolated test
copy securely. Live VM firewall and proxy behavior remain pending deployment
verification.

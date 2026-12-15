# Amnezia Panel

English | [Русский](README_RU.md)

A web panel for self-hosted Amnezia servers.

What administrators can do:

- Create users and give each of them an invite key.
- Group several VPN servers.
- Set an access period and a config limit for each user.
- Block and delete users and configs.
- See traffic per user and per server.

What users can do:

- Register with the invite key.
- Create, block, delete and re-download their configs in a web cabinet.
  A config is named when it is created. The connection in the AmneziaVPN app and the downloaded file get that name (the file name transliterated to Latin, e.g. `Moy_telefon.conf`). An Xray config also downloads as the client JSON (`Moy_telefon.json`), a Clash Verge / mihomo YAML (`Moy_telefon.yaml`) and an invariant report (`Moy_telefon_invariants.txt`); see [Xray client configs](#xray-client-configs).

The panel runs on its own VPS. It manages VPN servers over SSH with the same scripts the AmneziaVPN desktop client uses (`client/server_scripts`), so it works with servers that were set up by the app.

The design is in `docs/superpowers/specs/2026-09-26-amnezia-panel-design.md`.

## Supported protocols

| Container | Install from panel | Block / unblock | Traffic | Config issued as |
|---|---|---|---|---|
| AmneziaWG (`amnezia-awg2`, legacy `amnezia-awg`) | yes (awg2) | peer removed / re-added | yes | `vpn://` key, `.conf`, QR |
| WireGuard (`amnezia-wireguard`) | yes | peer removed / re-added | yes | `vpn://` key, `.conf`, QR |
| XRay VLESS (`amnezia-xray`) | yes (REALITY) | client removed / re-added, Xray restarts | yes (stats API) | `vpn://` key, `vless://` link, QR, client JSON, mihomo YAML, invariant report |
| OpenVPN (`amnezia-openvpn`) | yes | `ccd` disable / enable; delete revokes into the CRL | yes (per session) | `vpn://` key, `.ovpn`, QR |
| SOCKS5 (`amnezia-socks5proxy`) | yes (auth always on) | user line removed / re-added | yes (from the 3proxy log) | `socks5://` link, QR |
| Telemt (`amnezia-telemt`) | yes | user removed / re-added | not available | `tg://proxy` link, QR |
| MTProxy (`amnezia-mtproxy`) | yes | additional secret removed / re-added (the admin's main secret is not managed) | not available | `tg://proxy` link, QR |
| IKEv2 (`amnezia-ipsec`) | no, install it from the AmneziaVPN app | serial added to / removed from the CA's CRL; delete also removes the certificate | not available | `vpn://` key, `.mobileconfig` |

The QR code for the AmneziaVPN app is emitted in its scanner's format: a short payload (service links) is a single QR, a long `vpn://` key is a series of QR chunks (the same format as the Qt client: base64url of a QDataStream `magic 1984, count, index, QByteArray` frame — 850 data bytes per chunk with a 4-byte length prefix). The web cabinet shows the series with a pager — scan the frames in order and the app reassembles the key itself.

Changing the client list of Xray, SOCKS5, Telemt and MTProxy restarts that container, which drops its connections for a moment.

OpenVPN over Cloak or ShadowSocks and ShadowSocks over Xray are not supported: the current AmneziaVPN sources no longer contain server scripts for them.

Imported clients (created outside the panel) can be issued again only when the server holds everything the client needs: Xray, SOCKS5, Telemt and MTProxy clients can be; WireGuard, AmneziaWG, OpenVPN and IKEv2 clients cannot, because their private keys stayed on the client device.

### Xray client configs

Xray configs are rendered only from the live `/opt/amnezia/xray/server.json`, which the panel re-reads on every sync (at least every 15 minutes). The uuid, port, flow, serverName and shortId come from that file; the publicKey is derived from its private key locally in the panel (X25519, the same math as `xray x25519`). The private key is never sent back to the server, never stored in the panel database and never appears in a config, link or report. For a tcp+REALITY server three profiles are issued:

- **Amnezia mobile (Xray JSON)** — the vless outbound first, REALITY fingerprint `firefox`, a `tlshello` fragment `100-200`/`10-20` through the freedom outbound `frag` (`sockopt.dialerProxy`). Import this file on the phone. If it still fails on a mobile network, try fingerprint `ios` or fragment length `50-100`.
- **Clash Verge / mihomo (YAML)** — an importable config with the `chrome` fingerprint, no fragmentation (mihomo cannot `tlshello`) and `support-x25519mlkem768: false`.
- **`vless://` link** — it cannot carry the fragment or `dialerProxy`, so it only fits clients without fragmentation (Clash/desktop). For a phone use the JSON file.

Every download ships an invariant report: the core version (expected `26.7.28`, which Amnezia mobile is pinned to), REALITY `minClientVer` / `maxClientVer` / `maxTimeDiff`, `dest`, `serverNames` / `shortIds` and the client flows. Warnings ship with the config; a failed invariant (a `dest` pointing back at the server itself, empty `serverNames` or `shortIds`) blocks the download with a clear error until the server is fixed. The generator only reads `server.json`; fixing an invariant is a separate operator operation (backup, `xray run -test`, restart).

After any save or reinstall in the AmneziaVPN UI, wait for the next panel sync, then re-download and re-import the configs on all devices.

#### Tuning the profiles

In the web cabinet the settings live on the server page (Servers → the server → "Xray config profiles"), shown when the server runs `amnezia-xray`. The same is available over the admin API, without touching the server:

```bash
curl -X PATCH https://panel.example/api/admin/servers/1/containers/amnezia-xray/render-options \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"mobile_fingerprint": "ios", "fragment": {"length": "50-100"}}'
```

- `mobile_fingerprint` — REALITY fingerprint of the mobile profile: `chrome`, `firefox` (default), `safari`, `ios`, `android`, `edge` or `random`; it applies to every AmneziaVPN profile — the mobile JSON, the `vless://` link and the plain JSON (the "Config for AmneziaWG / WireGuard" block);
- `fragment.length` / `fragment.interval` — `from-to` ranges (defaults `100-200` / `10-20`; a common fallback is `50-100`); `packets` stays `tlshello`;
- `mihomo_fingerprint` — `chrome` (default), `firefox`, `safari`, `ios`, `android`, `edge` or `random`; only for the mihomo (Clash) YAML profile;
- `spider_x` — the REALITY spider path, default `""` (an empty path is sent as `/` in the `vless://` link).

PATCH merges the given keys; an explicit `null` resets a key to its default. GET on the same path returns the stored overrides and the effective values. The options live in the panel database (`server_containers.render_options_json`), are never written to `server.json` and survive syncs. They apply to configs rendered afterwards: re-download and re-import them on the devices. The invariant report lists the active overrides.

## Install

You need a Linux VPS with Docker and the compose plugin. With a DNS name that points to it, the panel gets a free public certificate; without one, see [Without a domain](#without-a-domain-self-signed-certificate).

1. Get the code:

   ```bash
   git clone https://github.com/VlDubr/amnezia-client.git
   cd amnezia-client/panel/deploy
   ```

2. Create the settings file:

   ```bash
   cp .env.example .env
   ```

   In `.env`, set `PANEL_DOMAIN`, `POSTGRES_PASSWORD` and `PANEL_TZ`. Generate the master key and put it into the `PANEL_MASTER_KEY=` line:

   ```bash
   openssl rand -base64 32
   ```

   > **Warning:** `PANEL_MASTER_KEY` encrypts the SSH credentials of your servers and the private keys of all configs in the database. Store a copy outside the server. Without it, a database backup cannot be restored, and every user will need new configs.

3. Start the stack (the Caddy image builds the web UI):

   ```bash
   docker compose up -d --build
   ```

4. Create the first administrator:

   ```bash
   docker compose exec backend python -m app.cli create-admin --login admin
   ```

Open `https://<PANEL_DOMAIN>/login` and sign in as the administrator. Administrators and users sign in on the same page; the panel then opens the area of the account's role.

### Without a domain (self-signed certificate)

The panel can run on the server's IP address with its own certificate:

1. In `.env`, set `PANEL_DOMAIN` to the server's IP address and `PANEL_TLS=self-signed`.
2. Make the certificate (valid for 10 years) before the first start, from `panel/deploy`:

   ```bash
   ./gen-self-signed-cert.sh 203.0.113.5
   ```

   It prints the certificate's SHA-256 fingerprint. Keep it: you compare it on the first connection. To see it
   again: `openssl x509 -in certs/panel.crt -noout -fingerprint -sha256`.
3. Start the stack as above and open `https://203.0.113.5/login`.

What to expect:

- **Browser:** it warns that the certificate is not trusted. Check the fingerprint in the certificate details, then
  accept it. Every browser and every user does this once.
- **AmneziaVPN app:** on the first sign-in it shows the fingerprint and asks to trust it. It then accepts only that
  certificate for that address; a different one is refused as a possible interception.
- **Replacing the certificate** (`FORCE=1 ./gen-self-signed-cert.sh ...`, then `docker compose restart caddy`)
  means everyone accepts the new one again.

## Add a server

In the admin UI (or with `POST /api/admin/servers`), give the server's address, the SSH user and a password or private key.

The panel stores the server's host key on first contact. It then imports every supported container it finds (see the table above) and the clients already on them. Imported clients appear under "Configs without owner" and keep working. Assign them to users when you are ready.

The SSH user needs `sudo` without a password, as for the desktop app.

If a server's host key changes (for example, after a reinstall), the panel stops working with that server until an administrator accepts the new key. **Check host key** opens a review showing the pinned fingerprint next to the one the server presents now; accepting is bound to that exact address, port and fingerprint, so a key swapped in between is refused. The review is available at any time, not only after an error.

Every parameter can be changed later with the **Edit** button — on a servers list row or in the server page header. Only the fields you actually changed are sent, so two administrators editing different parameters do not overwrite each other. The password and private key fields start empty: leave them empty to keep the stored secret, type a new one to replace it. A changed server address or client relay address only reaches configs issued afterwards — re-issue the configs on the devices.

### Cascaded servers: client address and SSH jump host

When clients connect through a relay rather than directly to the server (for example, a Russian entry forwarding to a foreign Xray), set **"Client address (relay)"**: that address goes into the client configs (`address`/`server`, `hostName`, the `vless://` link), while SSH management and the REALITY invariant checks stay bound to the server's real address. Empty means the server address is used. Limitation: the relay address applies to every container on the server and does not change the port; this fits an Xray 443→443 cascade, for other protocols make sure the relay forwards the right port.

When the server only accepts SSH from another host (for example, an exit node behind a firewall reachable only through an intermediate VPS), fill in the **SSH jump host**: address, port, user and a password or key. The panel reaches the server through that jump (an SSH tunnel); each hop's host key is stored separately. Jump secrets are encrypted in the database and never shown in the UI.

The **Edit** button changes any of these later: the jump address, port, user, credentials and the client relay address. Changing the port or the user needs no credentials — leave the jump password and key empty and the stored ones are reused. Pointing the jump at a different address does require a password or key. Clearing the jump address by hand is refused; use the explicit **Remove jump** button (or `PATCH {"ssh_jump": null}`), which can still be undone before saving. Changing the jump does not re-pin the server's stored host key.

Any PATCH that touches a connection field (`host`, `ssh_port`, `ssh_user`, `ssh_password`, `ssh_private_key`, `ssh_jump` — including removing the jump) must carry `expected_revision`, the `connection_revision` returned by `GET /api/admin/servers/{id}`, so a stale overwrite is refused with `409 server_modified`. Metadata-only edits (name, relay address, availability, capacity) do not need it.

**Check host key** and **Check jump host key** verify and accept each hop independently, so a changed jump key can be accepted without touching the server's key and vice versa. Inspection is `POST /api/admin/servers/{id}/host-key/inspect {target}`; accepting is bound to the observed address, port, fingerprint and connection revision. If the jump key mismatches (or is not pinned yet) while the server is being inspected, the panel reports it instead of pinning anything — inspect and accept the jump key first, then the server key.

Example for a Moscow → Germany → Netherlands cascade: server `31.76.54.100` (Germany, Xray), jump `194.87.216.254` (Netherlands), client address `89.37.193.163` (Moscow relay).

## Operations

- **Logs:** `docker compose logs -f backend`.
- **Backups:** a `pg_dump` runs every day into the `backups` volume and is kept for `BACKUP_KEEP_DAYS` days. To restore:

  ```bash
  gunzip -c panel-XXXX.sql.gz | docker compose exec -T db psql -U panel panel
  ```

  Use the same `PANEL_MASTER_KEY` as before.
- **Update:**

  ```bash
  git pull
  docker compose up -d --build
  ```

  Migrations run automatically on start.
- **If the panel goes down**, VPN servers keep working. Only the web UI, config issuing and automatic expiry pause, and pending work catches up after a restart.

## Managing users from the AmneziaVPN app

Open Settings → **Amnezia Panel** in the AmneziaVPN app and sign in with the panel address and an administrator login.

From there you can do the same user work as in the web admin area:

- list and create users (the invite key is shown once);
- set the config limit and the last day of access;
- block, unblock or delete a user, or issue a new invite key;
- issue configs on any server and show, block or delete them;
- see the traffic per server.

Servers are added and protocols are installed in the web admin area only.

## Server load

Once a minute the panel reads each server's load over the same SSH access. It runs one fixed read-only command (`/proc`, `/sys`, `df`); nothing is installed on the servers and no `sudo` is needed. It also records the hardware (CPU, cores, memory, disk, OS, network interface) when a server is added and once a day.

- **Users** see a level per server — low, medium, high or no data — and the servers in order from the least loaded; the first one is marked "Recommended" when its data is complete and its load is not high.
- **Administrators** see on the server page: the hardware, current values, 24-hour and 7-day charts, peaks and recommendations (for example: CPU above 80 % in the busiest 5 % of the day, disk almost full, channel width not set).

The level is the worst of the 15-minute averages of CPU, memory, channel use and recently active configs; below 50 % is low, 50–80 % medium, above 80 % high. Two values are set by hand on the server page, because they cannot be measured reliably without loading the channel of live users:

- **Channel width** (Mbit/s, each direction) — the page shows the network card speed and the 7-day peak as hints;
- **Expected active configs** — how many clients the server is sized for.

Until they are set, the channel and the clients do not count in the level. IKEv2, MTProxy and Telemt have no per-client traffic counters, so their clients are not counted as active. Samples are kept for 30 days.

## API

The REST API lives under `/api`. Its OpenAPI description is served at `/api/openapi.json`, and interactive docs are at `/api/docs`.

Clients authenticate with `POST /api/auth/login {login, password}`. The response carries the account's role; the client never sends one. Administrators and users are rows of one accounts table, and the role is checked on every request.

- Browsers get an HttpOnly session cookie plus a CSRF cookie. Requests that change data must send the CSRF cookie back in the `X-CSRF-Token` header.
- Other clients use the returned token as `Authorization: Bearer <token>`.

## Development

Backend (`panel/backend`, Python 3.12+, [uv](https://docs.astral.sh/uv/)):

```bash
cd panel/backend
uv sync
uv run pytest                 # unit + API tests; starts PostgreSQL in Docker via testcontainers
uv run pytest -m integration  # real AmneziaWG/WireGuard containers driven over SSH; needs Docker
```

To reuse an existing database instead of testcontainers, set `PANEL_TEST_DATABASE_URL=postgresql+asyncpg://...`.

Web UI (`panel/web`, Node.js 20+, React + Mantine):

```bash
cd panel/web
npm ci
npm run dev        # http://localhost:5173, proxies /api to a backend on :8000 (override with PANEL_API)
npm test           # component tests (Vitest + Testing Library + MSW)
npx playwright install chromium
npm run e2e        # browser tests: real backend with an in-memory VPN server + the production build
```

Everyone signs in at `/login`. The user cabinet is at `/`, the administrator area at `/admin`.

### Try it locally without VPN servers

The e2e launcher runs the real backend with an in-memory AmneziaWG server in place of every VPN server, so any address and password work when you add a server. Docker must be running.

```bash
cd panel/backend
uv run python -m tests.e2e_server      # API on http://127.0.0.1:8765, a temporary database
```

It creates the administrator `admin` with the password `Adm1n-Pa55w0rd!xyz`. The data is lost when it stops.

In a second terminal:

```bash
cd panel/web
npm ci
PANEL_API=http://127.0.0.1:8765 npm run dev   # PowerShell: $env:PANEL_API="http://127.0.0.1:8765"; npm run dev
```

Open `http://localhost:5173/login`. In the AmneziaVPN app, use the panel address `http://127.0.0.1:8765` (plain http is accepted only for this machine).

# Native nginx vhost

Deployment domains, IP addresses, and operator home paths below are anonymized
examples. Replace them with the target host settings before running commands.

`docker compose up` only brings up the Docker edge nginx, which listens on
`8786`/`8787` with a self-signed certificate. Public HTTPS is terminated one
layer above by the **host's own nginx**, which proxies into that edge:

```
browser ──HTTPS 443──> host nginx (Let's Encrypt)
                         └──HTTPS 8787──> Docker nginx (self-signed)
                              └──> avatar / admin / backend
```

That layer is not managed by compose, so it has to be set up once per machine.

## Files

| File | Role |
| --- | --- |
| `openvman.conf.template` | Source of truth. Edit this. |
| `deploy.sh` | Renders, backs up, validates and reloads the host vhost. |
| `146-openvman.conf` | What currently runs on the production host, kept for reference and asserted against the template by `backend/tests/config/test_https_edge_proxy.py`. |
| `openvman.conf` | Render output. Git-ignored — never edit by hand. |
| `clef-api.conf` | Independent source vhost for `decision-primary.example.com`; deployed to `/etc/nginx/conf.d/clef-api.conf`. |

## Grafana is internal-only

Since the 2026-12-07 intrusion (it started from a Grafana reachable from the internet), `location ^~ /grafana` allows only the office LAN range and localhost and denies everyone else, and `/openvman/grafana` returns 404 so the `/openvman/` prefix is not a second way in. LAN users who open the public URL reach nginx from the office router, which is inside the allowed range. `backend/tests/config/test_https_edge_proxy.py` fails if either rule is removed from the template or the rendered `146-openvman.conf`.

## Other projects on this domain

The template includes `/etc/nginx/openvman-extra/*.conf` inside the HTTPS
server block, just before the catch-all locations. Another project that needs
a path on this domain (for example `/arwin/`) drops its own `location` blocks
into that directory instead of editing this repository; nothing there is
version-controlled here, and an empty or missing directory changes nothing.

```sh
sudo install -d /etc/nginx/openvman-extra
sudo install -m 0644 my-project.conf /etc/nginx/openvman-extra/my-project.conf
sudo nginx -t && sudo systemctl reload nginx
```

Use `location ^~ /<prefix>/` so the openVman regex routes cannot take the
request, and keep the proxied app working under that prefix (relative asset
URLs). The `$openvman_connection_upgrade` map from this vhost is available for
WebSocket upgrades.

## Embedding without a token on the LAN

`https://<PUBLIC_DOMAIN>/api/embedding` needs a Bearer token from the internet
but not from the LAN. The host nginx checks the source address and adds the
token itself when a LAN request has no `Authorization` header; a request that
brings its own token is passed through unchanged, so a wrong one still gets 401.

This relies on internet clients reaching this host with their real address.
Check `access.log` first: LAN users who open the public URL show up as the
office router, while scanners must show public addresses. If the router rewrites
internet clients to a LAN address, do not install this.

| File in this directory | Install as |
| --- | --- |
| `embedding-lan.conf` | `/etc/nginx/conf.d/01-embedding-lan.conf` |
| `embedding-lan-location.conf` | `/etc/nginx/openvman-extra/embedding.conf` |

1. Replace the example LAN range and host address in `embedding-lan.conf`. The
   `01-` prefix matters: the file must load after any `map_hash_bucket_size`
   setting, or nginx reports that directive as a duplicate.
2. Write the token to a root-only file, never into the two files above. It holds
   one line, `"1:" "Bearer <token>";`. Use `EMBEDDING_DEV_BEARER_TOKEN` so it can
   be revoked without touching production callers, and update this file whenever
   that token is rotated.

   ```sh
   sudo install -d -m 0700 /etc/nginx/embedding-secrets
   sudo install -m 0600 /dev/null /etc/nginx/embedding-secrets/lan-token.map
   sudoedit /etc/nginx/embedding-secrets/lan-token.map
   ```

3. Run `sudo nginx -t && sudo systemctl reload nginx`.
4. Without a token, expect 200 from the LAN and 401 from outside it. Test the
   outside case from a network that does not leave through the office router.

Tokenless requests share 2 requests per second with a queue of 10, then get 429.
They go to the Docker edge through the host's LAN address instead of `127.0.0.1`
because the edge limits by source address; sharing `127.0.0.1` would use up the
quota of callers that do send a token. To turn this off, delete the two
installed files and reload nginx.

## Speech API without a key on the LAN

`https://<PUBLIC_DOMAIN>/api/speech/v1` works the same way as the embedding
setup above, with the same precondition about source addresses. The key belongs
to a dedicated account that the backend confines to these two endpoints, so
holding it gives access to nothing else. Usage is described in
[the caller guide](../../../docs/guides/intranet-speech-api.md).

| File in this directory | Install as |
| --- | --- |
| `speech-lan.conf` | `/etc/nginx/conf.d/01-speech-lan.conf` |
| `speech-lan-location.conf` | `/etc/nginx/openvman-extra/speech.conf` |

1. In the admin UI create a user account named `intranet-speech` (or set
   `SPEECH_API_SERVICE_USERNAME` to another name), grant it the `breeze` engine
   and the voices callers may use, then issue an API key for it. Create the
   account only after the backend version with this API is running: older
   versions treat it as an ordinary account.
2. Replace the example LAN range in `speech-lan.conf`.
3. Write the key to a root-only file as one line, `"1:" "Bearer <key>";`.

   ```sh
   sudo install -d -m 0700 /etc/nginx/speech-secrets
   sudo install -m 0600 /dev/null /etc/nginx/speech-secrets/lan-key.map
   sudoedit /etc/nginx/speech-secrets/lan-key.map
   ```

4. Run `sudo nginx -t && sudo systemctl reload nginx`.
5. Without a key, expect 400 (missing `X-Client`) from the LAN and 401 from
   outside it.

There is no request rate limit here because the backend already limits how many
run at once (`SPEECH_API_MAX_CONCURRENT`) and queues the rest. To turn the
key-less access off, delete the two installed files and reload nginx.

## Clef-Flash API domain

In this example, `decision-primary.example.com` points to `203.0.113.10`. The host nginx serves the
HTTP-01 challenge on port 80, redirects normal HTTP requests to HTTPS, and
proxies TLS requests to the API facade on `127.0.0.1:18100`. The dedicated
vhost in `clef-api.conf` is separate from `146-openvman.conf`.

The initial certificate setup uses the repository's pinned Certbot container
and shared Let's Encrypt directory. With DNS already pointed at this host and
port 80 reachable, install a temporary HTTP challenge vhost, issue the
certificate, then deploy the final vhost:

1. Install an HTTP-only server block for `decision-primary.example.com` at
   `/etc/nginx/conf.d/clef-api.conf`. It must serve
   `/.well-known/acme-challenge/` from `/usr/share/nginx/html` and return 404
   for other paths. Run `sudo nginx -t && sudo systemctl reload nginx`.
2. Read `LETSENCRYPT_EMAIL` from the host `.env`, then run the pinned Certbot
   image with `/usr/share/nginx/html:/var/www/certbot` and
   `infra/nginx/certs/letsencrypt:/etc/letsencrypt` mounted:

   ```sh
   docker run --rm \
     -v /usr/share/nginx/html:/var/www/certbot \
     -v "$PWD/infra/nginx/certs/letsencrypt:/etc/letsencrypt" \
     certbot/certbot@sha256:34ee91d2f43008eb78a007d22f23ed4b2eaa9a454cb27ca2c042b49527a695b4 \
     certonly --webroot -w /var/www/certbot \
     -d decision-primary.example.com -m "$LETSENCRYPT_EMAIL" --agree-tos --non-interactive
   ```

3. Copy `infra/nginx/native/clef-api.conf` to
   `/etc/nginx/conf.d/clef-api.conf`, then run `sudo nginx -t && sudo systemctl
   reload nginx`.

The existing `scripts/renew-letsencrypt.sh` renews every lineage in the shared
certificate directory, including `decision-primary.example.com`, and reloads host nginx.
The existing daily cron entry therefore manages renewal without a second job.

## Updating an already-deployed host

The host's nginx is a deployment target, not a source. Edit the template, then
push it out — an edit that is never deployed leaves the two silently diverged,
which is how `/static/` once went missing in production while the repository
looked correct:

```sh
./infra/nginx/native/deploy.sh --check   # diff only, changes nothing
./infra/nginx/native/deploy.sh           # back up, install, nginx -t, reload
```

`deploy.sh` rolls back to the backup if `nginx -t` rejects the result, so a bad
template cannot take the vhost down. It writes to `146-openvman.conf`, the
filename the production host actually loads; override `NGINX_CONFIG_PATH` for a
host that uses a different one.

### Getting reminded to deploy

Committing a template change does not deploy it, and CI cannot notice the gap
either — a GitHub runner has no `/etc/nginx` to compare against. The check has
to run on the deployment host, so it ships as a git hook installed per clone:

```sh
./infra/nginx/native/hooks/install.sh
```

It runs `deploy.sh --check` whenever a commit touches the template and prints
whether the host still matches. It never blocks a commit — deploying is a
separate, deliberate step, and a commit from a machine that is not the host is
perfectly normal.

A global `core.hooksPath` (gitleaks and similar) keeps working: that hook
chains into the repo-local one, so both run.

### Why the installed file is a copy, not a symlink

Symlinking `/etc/nginx/conf.d/` into the working tree looks tidier but couples
the public vhost to a developer path: the config lives under `/home/operator`,
which is `drwxr-x---`, so anything but root loses the whole vhost, and a
`git checkout` of another branch silently rewrites what production serves.
nginx only reads these files on start and reload, so such a break surfaces at
the next reload rather than at the moment it is introduced. Copying keeps the
deployed bytes stable until someone deploys on purpose, and `--check` recovers
the one thing the symlink was for — knowing whether the two agree.

## Deploying to a new host

Start the Compose stack from the profiles and service URLs configured in
`.env`, then run the one-time setup as the deployment user. The setup uses
`sudo` only for the host nginx files and reload; certbot itself runs in Docker.

```sh
docker compose up -d

./scripts/setup-public-https.sh
```

Use `setup-public-https.sh` only for a host that has no certificate yet; an
existing deployment is updated with `deploy.sh` above.

Set `PUBLIC_DOMAIN` and `LETSENCRYPT_EMAIL` in the repository root `.env`
before running setup. Explicit shell environment values override `.env` when a
one-off value is needed.

The script performs the whole initial flow:

1. Render the repository's nginx template.
2. Install a temporary HTTP-only ACME vhost when the certificate is absent.
3. Issue the initial certificate with the pinned certbot container.
4. Install the full HTTPS vhost and reload host nginx.
5. Install or replace one marked renewal block in the current user's crontab.

It is safe to rerun: an existing certificate is not reissued, the vhost is
validated before reload, and the cron block is replaced rather than appended.
Use `--dry-run` to print the planned operations without changing nginx,
certificates, or crontab.

| Variable | Default |
| --- | --- |
| `PUBLIC_DOMAIN` | `.env` *(required)* |
| `LETSENCRYPT_EMAIL` | `.env` *(required)* |
| `LETSENCRYPT_DIR` | `<repo>/infra/nginx/certs/letsencrypt` |
| `EDGE_UPSTREAM` | `127.0.0.1:8787` |
| `ACME_WEBROOT` | `/usr/share/nginx/html` |
| `NGINX_CONFIG_PATH` | `/etc/nginx/conf.d/146-openvman.conf` |
| `LETSENCRYPT_CRON_SCHEDULE` | `17 4 * * *` |
| `LETSENCRYPT_RENEW_LOG` | `<repo>/backend/logs/letsencrypt-renew.log` |

DNS must already point at this host, inbound port 80 must reach host nginx, and
the deployment user must have Docker and crontab access.

## Why `/openvman/` is not configurable

The admin bundle hard-codes the same prefix
(`frontend/admin/src/components/app/navigation.ts`). Making it a template
variable would let the two drift apart, so both sides keep it literal.

## 存取紀錄格式

這個 vhost 用 `openvman_timed` 格式寫 `/var/log/nginx/access.log`：預設欄位之外多 `rt=`（`$request_time`，整個請求含送完給客戶端的秒數）與 `urt=`（`$upstream_response_time`，上游回應秒數；靜態檔或 nginx 自己回應時是 `-`）。`rt` 大而 `urt` 小，代表時間花在送給客戶端。

# notices-mcp

A self-hosted MCP server that lets an MCP client, such as Claude, read the notices on a university portal without receiving the portal credentials.

- Three read-only tools: `list_notices`, `get_notices`, and `get_attachment`.
- The server logs in by itself. The user ID and the password never leave it, except to the portal.
- Notices that were unread on the portal stay unread there.
- Every notice that was fetched is archived with its attachments and stays readable after it has left the portal.
- Access to the portal is slow on purpose: tool calls at least 10 seconds apart, requests at least 1 second apart, and at most 200 requests per hour.

> [!IMPORTANT]
> The server supports one portal, which runs UNIVERSAL PASSPORT RX, and has been developed for that one only. Portals of other universities have not been tested and are not supported.
>
> The project is not released yet. The checks of the container and of the finished server against the real portal are still to be done.

Run it only on a machine that you manage yourself, because it holds your portal credentials. Follow the rules of your university for automated access, and do not raise the access limits without need.

## Setup

You need a Linux server (ARM64 or x86-64) with Docker Compose, a domain name, and a reverse proxy that provides HTTPS.

### 1. Secret files

The server reads the user ID, the password, and an access token from files. Run this with bash in the directory of the project. It asks for the user ID and the password and does not show them:

```sh
install -d -m 0700 secrets
rm -f secrets/mcp_token
openssl rand -hex 32 > secrets/mcp_token
for name in portal_user_id portal_password; do
  rm -f "secrets/$name"
  IFS= read -rsp "$name: " value; echo
  printf '%s' "$value" > "secrets/$name"
done
unset value
chmod 0444 secrets/*
```

The directory can be entered only by you. The files in it are readable, because Docker hands them to the container with their owner and mode, and the server runs there as user 10001. Do not loosen the mode of the directory. `secrets/` is ignored by Git and is not copied into the image. To keep the files elsewhere, set `SECRETS_DIR`.

### 2. Settings

```sh
cp .env.example .env
```

Set `PORTAL_BASE_URL` to the address of the portal up to and with `/uprx/`, and `PUBLIC_HOST` to the host name of your server. [.env.example](.env.example) explains all other settings. Never write a secret into `.env`.

The archive is kept in a volume that Docker manages. To choose a directory instead, create it for user 10001 and set `ARCHIVE_PATH`:

```sh
sudo install -d -m 0700 -o 10001 -g 10001 /srv/notices-archive
```

Use this directory for nothing else: the server empties the directory `cache` in it at every start. Never run two servers with the same archive.

### 3. Start

```sh
docker compose up -d --build
curl http://127.0.0.1:8765/healthz
```

The answer `{"status":"ok"}` tells that the server is running. If it does not start, `docker compose logs` names the setting that is missing or invalid.

### 4. HTTPS

The port is published only on `127.0.0.1`. Claude connects from the internet to port 443, so a reverse proxy has to add HTTPS. An example for nginx:

```nginx
server {
    listen 443 ssl;
    server_name notices.example;
    ssl_certificate     /etc/letsencrypt/live/notices.example/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/notices.example/privkey.pem;

    location = /mcp {
        proxy_pass http://127.0.0.1:8765;
        proxy_set_header Host $host;
        proxy_read_timeout 240s;
    }
}
```

- `Host` must arrive unchanged and equal `PUBLIC_HOST`; otherwise the server answers 421.
- `proxy_read_timeout` must be longer than `RESPONSE_TIME_SECONDS`.
- Anthropic publishes [the addresses that Claude connects from](https://platform.claude.com/docs/en/api/ip-addresses), if you want to admit only those.

### 5. Connector

In Claude (as of December 2026; Team and Enterprise plans do this in the organization settings):

1. Open [Connectors](https://claude.ai/customize/connectors), and choose **+ Add** and **Add custom connector**.
2. Enter `https://notices.example/mcp` with your own host name. Never put the token into the address.
3. As **Sign-in method** choose **API key**, paste the content of `secrets/mcp_token`, and under **Send as** choose **Authorization: Bearer**.
4. Click **Add**, and ask Claude for the list of notices.

In Claude Code:

```sh
claude mcp add --transport http notices https://notices.example/mcp \
  --header "Authorization: Bearer $(cat secrets/mcp_token)"
```

Everybody who has the token can read your notices. To replace it, delete `secrets/mcp_token`, repeat the `openssl` and the `chmod` command of step 1, run `docker compose up -d --force-recreate`, and change the connector.

## Operation

### What the archive holds

The archive contains your personal notices and attachments. It is not encrypted; use an encrypted disk. It contains no credentials. After the portal has rejected them, it holds a salted check value, by which the server notices that they were changed.

### Logs

`docker compose logs` shows for every call the time, the tool, the number of results, and error codes, but no titles, texts, file names, or addresses.

### Backup

Stop the server, so that the copy is consistent. For the volume that Docker manages:

```sh
docker compose stop
(umask 077; docker run --rm -v notices-mcp_archive:/data:ro python:3.14-slim-trixie \
  tar -C /data -cz . > notices-backup.tar.gz)
docker compose start
```

With `ARCHIVE_PATH`, copy that directory instead, as root. The backup contains your notices without encryption, so store it encrypted.

To restore it into an empty archive:

```sh
docker compose down
docker run --rm -i -v notices-mcp_archive:/data python:3.14-slim-trixie \
  tar -C /data -xz < notices-backup.tar.gz
docker compose up -d
```

`docker compose down -v` deletes the volume and with it the archive.

### Alert `archive_capacity`: the archive is full

The server stops archiving, deletes nothing, and still returns new notices directly from the portal. The alert tells the usage and the limit.

- If the limit is reached, check with `df -h` that the disk has enough space, raise `ARCHIVE_LIMIT_MB` in `.env`, and run `docker compose up -d`.
- If the disk is full, free some space; the server notices it. To move the archive instead, stop the server, copy the archive to the new directory as root, set `ARCHIVE_PATH`, and run `docker compose up -d`.

Notices that were fetched meanwhile are archived when they are requested again while they are on the portal.

### Alert `login_stopped`: the portal rejected the credentials

After one rejection the server does not log in any more, also after a restart, so that the account is not locked. Archived notices stay available. First check in a browser that you can log in.

- If the user ID or the password was wrong or has changed, repeat the commands from `for` to `chmod` of step 1 of the setup, and run `docker compose up -d --force-recreate`. The server notices the change and logs in again.
- If they are right, for example because the portal had a problem, clear the stop while the server is running:

  ```sh
  docker compose exec notices-mcp python -m notices_mcp clear-login-stop
  ```

### Alert `archive_write_failed`

Something could not be written. Check with `df -h` and `docker compose logs`, and with `ARCHIVE_PATH` also that the directory belongs to user 10001.

### Alert `survey_reminder`

The portal reminds you of unanswered surveys at login. Answer them in the browser; the server never does.

### Update

Make a backup, get the new version of the project, and run `docker compose up -d --build`. The archive stays.

## Development

Requires [uv](https://docs.astral.sh/uv/). It installs the right Python version.

```sh
uv sync
uv run pytest
uv run ruff check
uv run ruff format --check
uv run pyright
```

Tests never contact a real portal.

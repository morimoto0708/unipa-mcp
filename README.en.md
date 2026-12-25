# notices-mcp

[日本語](README.md)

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
curl http://127.0.0.1:8765/healthz   # or the address in HOST_ADDRESS
```

The answer `{"status":"ok"}` tells that the server is running. If it does not start, `docker compose logs` names the setting that is missing or invalid.

### 4. HTTPS

The container speaks plain HTTP, and by default its port is published only on `127.0.0.1`. Claude connects from the internet to port 443, so a reverse proxy outside the container has to add HTTPS. An example for nginx on the same machine, with a host name of its own:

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

To share a host name with other services, choose a path such as `/notices`, set `PUBLIC_PATH=/notices` in `.env`, run `docker compose up -d`, and add this to the existing `server` block:

```nginx
location = /notices/mcp {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host $host;
    proxy_read_timeout 240s;
}
```

The address for Claude is then `https://notices.example/notices/mcp`. The server also accepts requests from which the proxy has already removed the path.

- `Host` must arrive unchanged and equal `PUBLIC_HOST`; otherwise the server answers 421.
- `proxy_read_timeout` must be longer than `RESPONSE_TIME_SECONDS`.
- Admit only the addresses that need the server, so that the token alone is not enough. Anthropic publishes [the addresses that Claude connects from](https://platform.claude.com/docs/en/api/ip-addresses). In nginx, write one `allow` line into the `location` block for each of them and for every computer on which you use Claude Code, and then `deny all;`.

#### A proxy on another machine

If the proxy runs on another machine of your network, set `HOST_ADDRESS` in `.env` to the address of this machine in that network, such as `192.168.1.20`, run `docker compose up -d`, and use this address in `proxy_pass`. Do not use `0.0.0.0`; it would open the port in every network of the machine.

Between the proxy and the server nothing is encrypted: whoever can read the traffic there gets the token and your notices. Use only a network that you trust, or connect the two machines with a VPN such as WireGuard and set `HOST_ADDRESS` to the VPN address.

Let only the proxy connect. Docker passes published ports by firewalls such as `ufw`, so the rule belongs into the chain `DOCKER-USER`. With `192.168.1.10` as the address of the proxy:

```sh
sudo iptables -I DOCKER-USER -p tcp -m conntrack --ctorigdstport 8765 --ctdir ORIGINAL \
  ! -s 192.168.1.10 -j DROP
```

The rule is gone after a restart of the machine unless you save it. Afterwards check from a third machine that `curl http://192.168.1.20:8765/healthz` gets no answer.

### 5. Connector

In Claude (as of December 2026; Team and Enterprise plans do this in the organization settings):

1. Open [Connectors](https://claude.ai/customize/connectors), and choose **+ Add** and **Add custom connector**.
2. Enter `https://notices.example/mcp` with your own host name, and with the path if you chose one. Never put the token into the address.
3. As **Sign-in method** choose **API key**, paste the content of `secrets/mcp_token`, and under **Send as** choose **Authorization: Bearer**.
4. Click **Add**, and ask Claude for the list of notices.

In Claude Code:

```sh
claude mcp add --transport http notices https://notices.example/mcp \
  --header "Authorization: Bearer $(cat secrets/mcp_token)"
```

Everybody who has the token can read your notices. To replace it, delete `secrets/mcp_token`, repeat the `openssl` and the `chmod` command of step 1, run `docker compose up -d --force-recreate`, and remove the connector and add it again, because Claude does not let you change the sign-in of an existing one.

## Check with invented notices

This checks the container and the connection of a client without the portal, and needs no credentials for it. A project name of its own keeps the invented notices apart from your real archive. Run all of it in one shell in the directory of the project. If you have to open a new shell, run only the two `export` lines again before you go on:

```sh
export COMPOSE_PROJECT_NAME=notices-check HOST_ADDRESS= HOST_PORT=8766 ARCHIVE_PATH=
export PORTAL_BASE_URL=https://portal.invalid/uprx/ SECRETS_DIR="$HOME/notices-check-secrets"
install -d -m 0700 "$SECRETS_DIR"
rm -f "$SECRETS_DIR"/{portal_user_id,portal_password,mcp_token}
echo nobody > "$SECRETS_DIR/portal_user_id"
echo nothing > "$SECRETS_DIR/portal_password"
openssl rand -hex 32 > "$SECRETS_DIR/mcp_token"
chmod 0444 "$SECRETS_DIR"/*
docker compose build
docker compose run --rm -T --entrypoint python notices-mcp - /data < tools/dummy_archive.py
docker compose up -d
```

The second to last command prints a word for each attachment. Keep the words to yourself: a client that can name them has read the files. Then connect it to port 8766 with the new token, for example Claude Code on the same machine:

```sh
claude mcp add --transport http notices-check http://127.0.0.1:8766/mcp \
  --header "Authorization: Bearer $(cat "$SECRETS_DIR/mcp_token")"
```

`list_notices` cannot reach a portal, so it reports `stale` and shows the invented notices. The largest attachment is over the default of `MAX_BINARY_BYTES`: it is refused as binary content, and available only as base64 in many parts.

At the end, in the same shell, remove the connection, the container, and the invented notices:

```sh
claude mcp remove notices-check
docker compose down --volumes
rm -f "$SECRETS_DIR"/{portal_user_id,portal_password,mcp_token} && rmdir "$SECRETS_DIR"
unset COMPOSE_PROJECT_NAME HOST_ADDRESS HOST_PORT ARCHIVE_PATH PORTAL_BASE_URL SECRETS_DIR
```

`--volumes` deletes the archive of the project that is named in the first line above. In a shell without these variables it would delete your real archive.

## Operation

### What the archive holds

The archive contains your personal notices and attachments. It is not encrypted; use an encrypted disk. It contains no credentials. After the portal has rejected them, it holds a salted check value, by which the server notices that they were changed.

### Logs

`docker compose logs` shows for every call the time, the tool, the number of results, and error codes, but no titles, texts, file names, or addresses.

### Backup

Stop the server, so that the copy is consistent. This can take up to 75 seconds, because a running call first makes its notices unread again. For the volume that Docker manages:

```sh
docker compose stop
(umask 077; docker run --rm -v notices-mcp_archive:/data:ro python:3.14-slim-trixie \
  tar -C /data -cz . > notices-backup.tar.gz)
docker compose start
```

With `ARCHIVE_PATH`, put this path in place of `notices-mcp_archive`, here and when restoring. The backup contains your notices without encryption, so store it encrypted.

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
- If the disk is full, free some space; the server notices it. To move the archive instead, stop the server, copy the archive to the new directory with `sudo cp -a`, which keeps the owner, set `ARCHIVE_PATH`, and run `docker compose up -d`.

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

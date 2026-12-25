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
> The project is not released yet.

Run it only on a machine that you manage yourself, because it holds your portal credentials. Follow the rules of your university for automated access, and do not raise the access limits without need.

## Setup

You need a Linux server (ARM64 or x86-64) with Docker Compose, a domain name, and a reverse proxy that provides HTTPS.

### 1. Image

In the directory of the project:

```sh
docker build -t uniparx-mcp .
```

The server itself needs only this image and [docker-compose.yml](docker-compose.yml). To run it on another machine with the same kind of processor, transfer the image, and copy `docker-compose.yml` there:

```sh
docker save uniparx-mcp | ssh SERVER docker load
```

### 2. Start

Put `docker-compose.yml` into a directory of its own, such as `notices-mcp`, and create the file `.env` next to it:

```ini
PORTAL_BASE_URL='https://portal.example/uprx/'
PORTAL_USER_ID='your user ID'
PORTAL_PASSWORD='your password'
```

The address of the portal goes up to and with `/uprx/`. The single quotes keep characters such as `$` and `#` as they are; write a single quote in the password as `\'`. Instead of using `.env`, you can write the values into `docker-compose.yml` in place of `${…}`; then protect that file in the same way. Put them in single quotes there too, because otherwise a user ID such as `0123456` becomes another number, and write `$` as `$$` and a single quote as `''`. Use this way if the password ends with a backslash or has one before a single quote; `.env` cannot hold such a password. Start the server:

```sh
chmod 600 .env
docker compose up -d --wait --wait-timeout 60
curl http://127.0.0.1:8765/healthz   # or the address in HOST_ADDRESS
```

The answer `{"status":"ok"}` tells that the server is running. If it does not start, `docker compose logs` names the setting that is missing or invalid. The first start creates everything else:

| Path | Content |
|------|---------|
| `data/` | The archive. Use it for nothing else, and never run two servers with the same one. |
| `config/config.toml` | All other settings with their defaults |
| `config/mcp_token` | The access token for clients, random for every installation |

Both directories belong to user 10001, as which the server runs, and only this user and root can read them. Do not loosen their mode. Everybody who may use Docker on the machine can read the password, too.

### 3. Settings

Edit `config/config.toml` as root. For access through HTTPS, set `PUBLIC_HOST` to the host name of your server; all other settings can stay as they are. Then restart the server:

```sh
docker compose restart
```

After a change of `.env` or `docker-compose.yml`, run `docker compose up -d` instead.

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

To share a host name with other services, choose a path such as `/notices`, set `PUBLIC_PATH = "/notices"` in `config/config.toml`, run `docker compose restart`, and add this to the existing `server` block:

```nginx
location = /notices/mcp {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host $host;
    proxy_read_timeout 240s;
}
```

The address for Claude is then `https://notices.example/notices/mcp`. The server also accepts requests from which the proxy has already removed the path.

- `Host` must arrive unchanged and equal `PUBLIC_HOST`; otherwise the server answers 421. It answers 404 if `PUBLIC_PATH` does not match the path, or if the server was not restarted after the change.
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
3. As **Sign-in method** choose **API key**, paste the content of `config/mcp_token` (`sudo cat config/mcp_token` shows it), and under **Send as** choose **Authorization: Bearer**.
4. Click **Add**, and ask Claude for the list of notices.

In Claude Code:

```sh
claude mcp add --scope user --transport http notices https://notices.example/mcp \
  --header "Authorization: Bearer $(sudo cat config/mcp_token)"
```

Everybody who has the token can read your notices. To replace it, delete `config/mcp_token`, run `docker compose restart`, which creates a new one, and remove the connector and add it again, because Claude does not let you change the sign-in of an existing one.

## Check with invented notices

This checks the container and the connection of a client without the portal, and needs no credentials for it. A directory of its own keeps the invented notices apart from your real archive. Build the image, and run this in the directory of the project:

```sh
mkdir notices-check
cp docker-compose.yml notices-check/
cd notices-check
cat > .env <<'END'
PORTAL_BASE_URL=https://portal.invalid/uprx/
PORTAL_USER_ID=nobody
PORTAL_PASSWORD=nothing
HOST_PORT=8766
END
docker compose run --rm -T --entrypoint python uniparx-mcp - /data < ../tools/dummy_archive.py
docker compose up -d
```

The second to last command prints a word for each attachment. Keep the words to yourself: a client that can name them has read the files. Then connect it to port 8766 with the token of this installation, for example Claude Code on the same machine:

```sh
claude mcp add --transport http notices-check http://127.0.0.1:8766/mcp \
  --header "Authorization: Bearer $(sudo cat config/mcp_token)"
```

`list_notices` cannot reach a portal, so it reports `stale` and shows the invented notices. The largest attachment is over the default of `MAX_BINARY_BYTES`: it is refused as binary content, and available only as base64 in many parts.

At the end, in `notices-check`, remove the connection, the container, and the invented notices:

```sh
claude mcp remove notices-check
docker compose down
cd ..
sudo rm -r notices-check
```

## Operation

### What the archive holds

The archive contains your personal notices and attachments. It is not encrypted; use an encrypted disk. It contains no credentials. After the portal has rejected them, it holds a salted check value, by which the server notices that they were changed. They are only in `.env`.

### Logs

`docker compose logs` shows for every call the time, the tool, the number of results, and error codes, but no titles, texts, file names, or addresses.

### Backup

Stop the server, so that the copy is consistent. This can take up to 75 seconds, because a running call first makes its notices unread again. In the directory with `docker-compose.yml`:

```sh
docker compose stop
sudo sh -c 'umask 077; tar -czf notices-backup.tar.gz data config'
docker compose start
```

The backup contains your notices and the token without encryption, so store it encrypted. `.env` is not in it.

To restore it, put `docker-compose.yml` and `.env` into a directory without `data` and `config`, and run there:

```sh
sudo tar -xpzf notices-backup.tar.gz
docker compose up -d
```

### Alert `archive_capacity`: the archive is full

The server stops archiving, deletes nothing, and still returns new notices directly from the portal. The alert tells the usage and the limit.

- If the limit is reached, check with `df -h` that the disk has enough space, raise `ARCHIVE_LIMIT_MB` in `config/config.toml`, and run `docker compose restart`.
- If the disk is full, free some space; the server notices it. To move the archive instead, stop the server, copy `data` to the new place with `sudo cp -a`, which keeps the owner, put the new path in place of `./data` in `docker-compose.yml`, and run `docker compose up -d`.

Notices that were fetched meanwhile are archived when they are requested again while they are on the portal.

### Alert `login_stopped`: the portal rejected the credentials

After one rejection the server does not log in any more, also after a restart, so that the account is not locked. Archived notices stay available. First check in a browser that you can log in.

- If the user ID or the password was wrong or has changed, correct them in `.env`, and run `docker compose up -d`. The server notices the change and logs in again.
- If they are right, for example because the portal had a problem, clear the stop while the server is running:

  ```sh
  docker compose exec uniparx-mcp python -m notices_mcp clear-login-stop
  ```

### Alert `archive_write_failed`

Something could not be written. Check with `df -h` and `docker compose logs`, and with `sudo ls -ln data` that the files belong to user 10001.

### Alert `survey_reminder`

The portal reminds you of unanswered surveys at login. Answer them in the browser; the server never does.

### Update

Make a backup, build or load the new image, compare your `docker-compose.yml` with the new one, and run `docker compose up -d`. The archive, the settings, and the token stay.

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

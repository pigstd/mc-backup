# mc-backup usage

This project is meant to run on the Minecraft host. The examples below assume
the server lives at:

```text
/srv/minecraft
/srv/minecraft/world
```

## Install on the remote host

From this repo on your local machine:

```sh
MINECRAFT_HOST=minecraft-host
rsync -av --exclude .git ./ "$MINECRAFT_HOST:~/mc-backup/"
ssh "$MINECRAFT_HOST"
cd ~/mc-backup
cp config.example.json config.json
python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(32))
PY
```

Put the generated token into `config.json`.

If Minecraft is already running outside this service, stop it first. After this
service starts Minecraft, use the API or systemd to control it.

Manual run:

```sh
python3 mcbackupd.py config.json
```

Systemd run:

```sh
sudo install -m 0644 systemd/mcbackupd.service /etc/systemd/system/mcbackupd.service
sudo systemctl daemon-reload
sudo systemctl enable --now mcbackupd
sudo systemctl status mcbackupd
```

## Minimal API

Set these locally:

```sh
HOST=minecraft-host
PORT=8123
T='your-token'
```

Check that the API service is accepting requests (no token required):

```sh
curl "http://$HOST:$PORT/health"
```

List backups and server status, ordered oldest to newest:

```sh
curl "http://$HOST:$PORT/b?t=$T"
```

Create a backup with generated datetime name:

```sh
curl -X POST "http://$HOST:$PORT/b?t=$T"
```

Create a named backup:

```sh
curl -X POST "http://$HOST:$PORT/b?t=$T&n=before-nether"
```

Delete a backup:

```sh
curl -X DELETE "http://$HOST:$PORT/b/before-nether?t=$T"
```

Restore a backup and restart Minecraft afterwards:

```sh
curl -X POST "http://$HOST:$PORT/r/before-nether?t=$T"
```

Restore a backup and leave Minecraft stopped:

```sh
curl -X POST "http://$HOST:$PORT/r/before-nether?t=$T&restart=0"
```

Start, stop, or restart Minecraft:

```sh
curl -X POST "http://$HOST:$PORT/s/start?t=$T"
curl -X POST "http://$HOST:$PORT/s/stop?t=$T"
curl -X POST "http://$HOST:$PORT/s/restart?t=$T"
```

Every response is JSON. Successful mutating calls include `"ok": true`; backup
calls also include `"name"`.

## Config notes

- `server_dir` defaults to `/srv/minecraft`.
- `world_dir` defaults to `world` under `server_dir`.
- `backups_dir` defaults to `backups` under `server_dir`.
- `server_command: null` auto-detects `server.jar`, or exactly one `*.jar`.
- Set `server_command` explicitly if you want memory flags, for example:

```json
"server_command": [
  "java",
  "-Xms1G",
  "-Xmx2G",
  "-jar",
  "fabric-server-mc.26.1.2-loader.0.19.2-launcher.1.1.1.jar",
  "nogui"
]
```

## Security

The service uses HTTP token auth, not TLS. Keep the port firewalled to trusted
users, or bind `host` to `127.0.0.1` and access it through an SSH tunnel:

```sh
ssh -L 8123:127.0.0.1:8123 minecraft-host
curl "http://127.0.0.1:8123/b?t=$T"
```

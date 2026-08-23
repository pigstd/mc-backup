# mc-backup HTTP API

Base URL examples below use `http://HOST:8123` and `$T` as the token.

## Auth

Use the shortest form:

```sh
?t=$T
```

The service also accepts `?token=$T` and `Authorization: Bearer $T`.

## Endpoints

```sh
curl "http://HOST:8123/health"
curl "http://HOST:8123/b?t=$T"
curl -X POST "http://HOST:8123/b?t=$T"
curl -X POST "http://HOST:8123/b?t=$T&n=before-nether"
curl -X DELETE "http://HOST:8123/b/before-nether?t=$T"
curl -X POST "http://HOST:8123/r/before-nether?t=$T"
curl -X POST "http://HOST:8123/r/before-nether?t=$T&restart=0"
curl -X POST "http://HOST:8123/s/start?t=$T"
curl -X POST "http://HOST:8123/s/stop?t=$T"
curl -X POST "http://HOST:8123/s/restart?t=$T"
```

`GET /health` is an unauthenticated liveness check. It returns HTTP 200 when
`mcbackupd` is accepting HTTP requests and does not report the Minecraft
server's process state:

```json
{ "ok": true }
```

## Response shapes

List backups and server status:

```json
{
  "ok": true,
  "server": "running",
  "backups": [
    {
      "name": "20260618-170501",
      "created_at": "2026-06-18T17:05:01+08:00",
      "created_by": "alice",
      "status": "ready"
    }
  ]
}
```

Create/delete/restore/lifecycle responses:

```json
{ "ok": true, "name": "before-nether" }
{ "ok": true, "server": "stopped" }
```

Failure:

```json
{ "ok": false, "error": "unauthorized" }
```

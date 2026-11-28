# Run in container

The image requires a config file: its entrypoint runs `python -m src.main --conf config.ini`.
Environment variables override values inside that file, but they do not replace it. The image
cannot be configured through environment variables alone.

## Published images and tags

The Docker workflow publishes an image on a push to `main` and on a `v*` tag. Publishing
waits for a successful `CI` run for the exact commit. CI runs for pushes to `main` and
`develop` and for pull requests, not for tags, so tag a commit that already has a CI run
(for example a commit merged to `main`). A tag on a commit that never ran CI fails closed
after the ten-minute no-run deadline instead of publishing an untested image. A manual
`workflow_dispatch` run uses the same gate.

## Docker Compose (recommended)

Create the config file before starting the service. Compose mounts `./config.ini`
unconditionally, so the mount fails or misbehaves when the path does not exist.

```bash
cp .env.example .env
# Edit .env and set DISCORD_TOKEN plus the provider keys you use.
cp config.ini.example config.ini
# Replace every placeholder in config.ini (tokens, keys, channel names) with a
# real value; config.ini.example ships placeholders, not working credentials.
# If every value comes from .env, an empty config file is enough:
# touch config.ini
docker compose up -d
```

If `config.ini` is missing, Docker creates a directory at that path. The bot then exits
because it cannot read the config file.

The shipped `docker-compose.yml`:

- pulls the published image `ghcr.io/johndotpub/discordianai:latest`; the local `build: .`
  line is commented out, so `docker compose up` does not include changes in your checkout.
  Uncomment `build: .` or build and tag the image yourself when testing local changes;
- injects `.env` into the container with `env_file: [.env]`, so secrets stay out of the
  compose file;
- mounts `./config.ini` read-only at `/app/config.ini`;
- publishes the health endpoint on `127.0.0.1:8080` and sets `HEALTH_HOST=0.0.0.0`
  inside the container so the published port is reachable from the host;
- defines a `healthcheck` that calls `http://127.0.0.1:8080/health` with Python's
  standard-library `urllib.request`; it fails when the endpoint reports unhealthy or
  cannot be reached;
- bounds Docker's default `json-file` log driver at three files of 10 MB each, so a
  long-running container cannot fill the host disk with container logs. Adjust
  `logging.options.max-size` and `max-file`, or configure a remote logging driver, when
  a different retention window is required.

For a non-container deployment, the shipped `contrib/logrotate/discordianai` fragment
rotates a supervisor-owned `bot.log` with `copytruncate`. Replace its log path and the
`USER GROUP` placeholders on the `su` line as described in [Daemon.md](Daemon.md).

Check the running service:

```bash
docker compose ps
curl -fsS http://127.0.0.1:8080/health
```

`/health` returns 200 only when the bot and its configured providers are healthy.
`/health/live` and `/health/ready` are also available for liveness and readiness probes.
The health server binds `127.0.0.1:8080` by default; set `HEALTH_HOST=0.0.0.0` whenever
you publish the port.

Logs are written to stderr, so use `docker compose logs` (which captures both streams) or
your supervisor's log capture. Redirecting stdout alone produces an empty file. The
container does not write to `./logs` or `./data`.

## docker run

```bash
docker build . -t discordianai:latest
cp .env.example .env
# Edit .env and set DISCORD_TOKEN plus the provider keys you use.
cp config.ini.example config.ini
docker run --restart always \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  --env-file .env \
  -p 127.0.0.1:8080:8080 \
  -e HEALTH_HOST=0.0.0.0 \
  -v "$(pwd)/config.ini:/app/config.ini:ro" \
  discordianai:latest
```

Replace the placeholder values in the copied `config.ini` with real tokens, keys, and
channel names before starting the container; the example file is a template.

The `--env-file .env` flag reads the file created above; keep it out of version control and
restrict its permissions. The bot does not read Docker secret files.

The image defines the same `/health` `HEALTHCHECK` as the compose file, so `docker ps`
reports the container as unhealthy when the bot or its providers stop responding.

The Dockerfile healthcheck targets `http://127.0.0.1:8080/health` with the port
hardcoded. If you change `HEALTH_PORT`, update the Dockerfile (or parameterise the check
with an `ARG` whose default stays `8080`) to match; otherwise the check probes the wrong
port and reports the container unhealthy.

The `-v` mount is required because the entrypoint passes `config.ini` to `--conf`. Create
the file first with `cp config.ini.example config.ini`, or with `touch config.ini` when
every value comes from `.env`. If the file is missing, Docker creates a directory at
`$(pwd)/config.ini` and the bot exits because it cannot read the config file. Replace
`$(pwd)/config.ini` with the actual path if it lives elsewhere.

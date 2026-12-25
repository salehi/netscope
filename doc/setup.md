# Setup & Running

## Requirements

- Docker, or Python 3.12+ with [uv](https://docs.astral.sh/uv/)
- MaxMind GeoLite2 `.mmdb` database files (see below)

## Dependencies

Dependencies are declared in `pyproject.toml` and locked in `uv.lock`. The
Dockerfile installs them with uv, so nothing is needed on the host. After
changing `pyproject.toml`, refresh the lock file inside Docker:

```bash
docker build --target base -t netscope:base .
docker run --rm --user "$(id -u):$(id -g)" -e UV_CACHE_DIR=/tmp/uv \
  -v "$PWD":/app netscope:base uv lock
```

## Obtaining the Databases

Download URLs are stored in `mmdb_urls`. You need a free MaxMind account to
download GeoLite2 databases.

Place the following files in the project root:

```
GeoLite2-ASN.mmdb
GeoLite2-City.mmdb
GeoLite2-Country.mmdb
```

MaxMind updates these databases weekly. Re-download and replace the files to
keep data current.

## Running the Server

```bash
docker-compose up -d --build
```

The server listens on `0.0.0.0:8000`.

Without Docker: `uv run server.py`.

## Running the Tests

The tests need no network:

```bash
docker build -t netscope .
docker run --rm --network none -v "$PWD/tests":/app/tests:ro netscope \
  python -m unittest discover tests
```

## Verifying It Works

```bash
# JSON response
curl http://localhost:8000/ip/8.8.8.8

# HTML response (open in browser, or with curl)
curl -H "Accept: text/html" http://localhost:8000/ip/8.8.8.8

# ASN reverse lookup — JSON
curl http://localhost:8000/api/asn-networks/15169

# ASN reverse lookup — HTML
curl -H "Accept: text/html" http://localhost:8000/asn/15169
```

## Architecture Notes

- All three `.mmdb` databases are opened **once at startup** and kept open
  for the lifetime of the process. This avoids repeated file-open overhead
  and is safe because MaxMind databases are read-only.
- HTML templates (`html/*.html`) are also loaded once at startup into
  `string.Template` objects. No disk I/O happens per request for rendering.
- The server has no authentication, rate limiting, or caching. It is
  intended for local / trusted-network use.
- The ASN reverse lookup (`/asn/{asn}`) performs a full database scan on
  every request. Keep this in mind for high-traffic environments.

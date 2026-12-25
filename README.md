# netscope

A self-hosted lookup service for IP addresses, networks and domains. Provides a web interface and REST API. IP and network lookups work offline from MaxMind GeoLite2 databases; domain lookups query the live internet.

## Features

- **IP lookup** — country, city, coordinates, timezone, and ASN for any IPv4/IPv6 address
- **Domain lookup** — registration and age, IP addresses, DNS, email setup, SSL certificate, website and basic SEO facts
- **ASN lookup** — all network prefixes and countries for an Autonomous System
- **Country lookup** — all AS networks registered in a given country
- **Organization search** — find ASNs by company name
- **Multi-country search** — find ASes spanning multiple specified countries
- **CIDR calculator** — subnet details and divider tool
- **Bulk lookup** — up to 100 IPs per request
- **Content negotiation** — returns HTML for browsers, JSON for API clients

## Requirements

- Docker, or Python 3.12+ with [uv](https://docs.astral.sh/uv/)
- MaxMind GeoLite2 databases (free account required at maxmind.com):
  - `GeoLite2-ASN.mmdb`
  - `GeoLite2-City.mmdb`
  - `GeoLite2-Country.mmdb`
- For domain lookups only: outbound DNS and TCP ports 43, 80 and 443

## Setup

**Docker Compose:**

```bash
# Place the three GeoLite2-*.mmdb files in the project root
docker-compose up -d --build
```

**Without Docker:**

```bash
# Place the three GeoLite2-*.mmdb files in the project root
uv run server.py
```

The server starts on port `8000`. Database loading and cache building takes a few seconds on first start.

## API

All endpoints accept both HTML (`text/html`) and JSON (`application/json`) via the `Accept` header.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/ip/{ip}` | IP lookup (supports CIDR: `/ip/1.1.1.0/24`) |
| `GET` | `/domain/{name}` | Domain lookup (e.g. `/domain/example.com`) |
| `GET` | `/api/domain/{name}/{section}` | One part of it: `registration`, `dns`, `ssl` or `web` |
| `GET` | `/myip` | Your own IP: plain text, or JSON / HTML via `Accept` |
| `GET` | `/asn/{asn}` | ASN lookup (e.g. `/asn/15169` or `/asn/AS15169`) |
| `GET` | `/country/{iso}` | All networks in a country (e.g. `/country/US`) |
| `GET` | `/country-search?q=` | Search countries by ISO code or name |
| `GET` | `/search?q=` | Search organizations by name |
| `GET` | `/multi-country?q=` | ASes spanning multiple countries (comma-separated ISOs) |
| `GET` | `/asn/{asn}/country/{iso}` | Networks for an ASN filtered by country |
| `GET` | `/cidr/{prefix}` | CIDR subnet details |
| `GET` | `/subnet?q=` | Interactive subnet divider |
| `POST` | `/bulk` | Bulk IP lookup (JSON array, max 100) |
| `GET` | `/health` | Health check with database stats |

**Examples:**

```bash
curl http://localhost:8000/ip/8.8.8.8
curl http://localhost:8000/domain/example.com
curl http://localhost:8000/asn/15169
curl http://localhost:8000/search?q=Cloudflare
curl -X POST http://localhost:8000/bulk \
  -H "Content-Type: application/json" \
  -d '["1.1.1.1", "8.8.8.8", "9.9.9.9"]'
```

## CLI

A command-line lookup tool is included:

```bash
python cli.py -ip 8.8.8.8
```

## Domain lookups

- Data comes straight from IANA, the domain's registry and registrar, DNS, and the domain's own servers. No third-party services or API keys.
- Results are never stored; each request is a fresh lookup and can take several seconds.
- The server never connects to private or internal addresses.
- There is no rate limiting. Add it in your reverse proxy if the service is public.

## License

Uses MaxMind GeoLite2 data — see [MaxMind's license](https://www.maxmind.com/en/geolite2/eula) for terms.

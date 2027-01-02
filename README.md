# SPA crawler

[![CI](https://github.com/hu553in/spa-crawler/actions/workflows/ci.yml/badge.svg)](https://github.com/hu553in/spa-crawler/actions/workflows/ci.yml)

CLI crawler for mirroring modern SPAs and Next.js-style sites into static files.

## What it does

- Optionally logs in through a browser form
- Crawls rendered pages with Playwright/Crawlee
- Saves HTML pages and same-origin assets, including query-based variants
- Discovers links from DOM, Next.js data, intercepted responses, and configured entrypoints
- Exports observed redirects for the bundled Caddy site

## Requirements

- Python 3.15 or newer
- `uv`
- Make
- Playwright-compatible browser dependencies
- Docker with Docker Compose v2 for published crawler images and the static-serving stack

## Setup

```bash
make ensure-env
uv run --locked --no-dev playwright install chromium
```

Published image:

```bash
docker pull ghcr.io/hu553in/spa-crawler:latest
```

CI publishes the crawler image on pushes to `main`. Manual runs only check the crawler and site
images unless you select `publish` on `main`. Use `latest` for `main`, `sha-*` for a commit, or pin
`ghcr.io/hu553in/spa-crawler@sha256:<digest>` for an immutable deployment.

Local image:

```bash
docker build -f Dockerfile.spa-crawler -t spa-crawler .
```

## Configuration

Run `make help` for all CLI options. Environment variables used by the crawler or serving stack:

| Name                            | Purpose                                      |
| ------------------------------- | -------------------------------------------- |
| `SPA_CRAWLER_LOGIN`             | Login value used by authenticated crawls     |
| `SPA_CRAWLER_PASSWORD`          | Password value used by authenticated crawls  |
| `CRAWLEE_MEMORY_MBYTES`         | Crawlee memory budget                        |
| `CRAWLEE_MAX_USED_MEMORY_RATIO` | Crawlee memory pressure threshold            |
| `ENABLE_BASIC_AUTH`             | Enables basic auth in the bundled Caddy site |
| `BASIC_AUTH_USER`               | Caddy basic auth username                    |
| `BASIC_AUTH_PASSWORD_HASH`      | Caddy password hash                          |

Defaults:

- include links: the base path and its descendants
- exclude links: the login path and its descendants when login is required
- API path prefixes: empty

The link filters apply to discovered pages and additional entrypoints. The base URL and login
bootstrap are always used to start the crawl.

## Usage

Crawl with `.env` from a checkout (prompts for the base URL and requires login by default):

```bash
make crawl
```

For a site without authentication:

```bash
uv run --locked --no-dev --env-file .env python3 -m spa_crawler --base-url https://example.com --no-login-required
```

Docker uses the [Playwright seccomp profile][playwright-seccomp] to run Chromium's sandbox as a
non-root user. From a checkout, pass the bundled `docker/playwright-seccomp.json` profile:

```bash
mkdir -p out
docker run --rm \
  --security-opt seccomp=docker/playwright-seccomp.json \
  -v "$(pwd)/out:/app/out" \
  ghcr.io/hu553in/spa-crawler:latest \
  --base-url https://example.com \
  --no-login-required
```

Without a checkout, download `docker/playwright-seccomp.json` from the matching repository revision
first. On Linux, the bind-mounted `out` directory must be writable by the container's `app` user
(UID 1000). For authenticated crawls, pass `SPA_CRAWLER_LOGIN` and `SPA_CRAWLER_PASSWORD` as
environment variables. The image supports only headless mode. Replace the published image name with
`spa-crawler` to run the local image.

[playwright-seccomp]: https://playwright.dev/python/docs/docker#crawling-and-scraping

## Output

```text
out/
  redirects.caddy  # observed redirects
  pages/           # HTML pages (index.html and index-slash.html)
  pages_q/         # query-based HTML variants
  assets/          # same-origin assets
  assets_q_typed/  # query asset variants with extensions for serving
  rsc_q/           # captured Next.js Flight variants
```

HTML lookup ignores Next.js's `_rsc` cache key. Flight requests keep their captured query keys and
are served separately from HTML.

Reset default `out/` snapshots and Crawlee `storage/` state:

```bash
make clean
```

## Static serving

After a crawl, run `make start-spa` and open `http://127.0.0.1:8080`. The image contains a copy of
`out/`. Run `make restart-spa` to rebuild it after a new crawl, or `make stop-spa` to stop it.

`Caddyfile` imports `/srv/redirects.caddy`, normalizes non-GET/HEAD methods with `303`, and maps
page, asset, and query-variant paths to the generated files.

## Limitations

- Crawling is heuristic; hidden routes can be missed
- Authenticated crawls should use low concurrency
- Some streaming, dynamic, or auth-protected assets cannot be captured reliably
- Check the exported pages and assets you need; a crawl can finish with failed requests

## Ethics and legality

Only crawl content that you are authorized to access, store, and redistribute.

## Development

Requires Make, Bun, `lefthook`, `actionlint`, and `shellcheck`, plus Docker with Docker Compose v2
for `make check-config`.

```bash
make install-deps
make check
```

Run `make check-static` to skip the vulnerability audit, Docker config check, and tests. Append
`-fix` to either target to apply fixes first. For optional Git hooks, install Cocogitto (`cog`) and
run `lefthook install`.

## License

[MIT](LICENSE)

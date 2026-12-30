# server-rent

For people whose code is written by AI agents: rent a big server for an hour, run builds and tests there, delete it. The full description is in Russian: [README.md](README.md).

## How it works

1. An agent asks for a check by name (`tools/remote-check.py frontend-full`). It holds no provider key.
2. The dispatcher on your host (`scripts/buildbox.py`) checks the allowlist, takes a standing server or rents one.
3. One commit travels: no history, no untracked files, no secret-like files.
4. The backend suite runs in parts at the same time, each with its own database.
5. The verdict is an exit code bound to the run id and the commit, never text from the log. Exit 75 means «no server, run it locally».
6. A separate reaper deletes the server.

## Rules

- At most two servers, 16 cores and 32 GB each.
- A second one only when the first is loaded at 70 % or more (or is out of memory) and the wait would exceed 10 minutes. Without a load measurement the reserved cores decide.
- Deleted after 10 idle minutes (the reaper ticks every 5); 6 hours of age at most.
- No secrets on the server.
- Only servers this tool created are deleted: name and id must match, and the id is recorded only when the creation time fits the order.

## Measured

One machine, one project; durations, not green results. See [docs/measurements.md](docs/measurements.md).

| What | Own host, 8 cores | Rented, 16 cores |
|---|---|---|
| Frontend, full check | 17–20 min | 10.5 min |
| Backend unit suite | about 30 min | 6.5–6.8 min in 12 parts |
| First setup | – | about 5.6 min |

About 35 RUB per hour for 16 cores and 64 GB at the time of measuring. The tool orders 32 GB; that price is not listed here.

## Start

You need Linux or macOS, Python 3.11+, git, ssh and a [Serverspace](https://serverspace.kz) account. Run `bash scripts/check.sh` (it orders nothing), then follow «Install» in [SKILL.md](SKILL.md); on macOS [docs/install-mac.md](docs/install-mac.md) (in Russian).

## Limitations

- Node.js projects with vitest or Playwright, Python projects with uv and pytest (`python-full`: Python 3.13, a PostgreSQL 16 per run). `backend-full` is an example for Prisma, PostgreSQL, Redis, vitest and Next.js; edit `box/backend-full.json`.
- `ratsia-full` is the full check of one project («Ratsia»: a Python service and browser walks in Node.js), see `box/ratsia-full.json`.
- One provider, Serverspace. There is no ready adapter for others: rewrite the class `Provider` and `order_body` in `scripts/buildbox.py`.
- Only the reaper on your host deletes servers. If the host is off, the server keeps costing money.
- The server runs unreviewed code and can reach the internet. Never run anything that comes back from it.
- Server setup is written for location `ds1` (Moscow). Playwright browsers are copied from your host and must be Linux builds; on macOS `scripts/linux_browsers.py` downloads them.
- Reports and alerts are in Russian.

[MIT](LICENSE)

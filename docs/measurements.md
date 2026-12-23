# Measurements

One rented machine, one project (a Node frontend and a Node backend), December 2026. Your numbers will differ.

Server: 16 vCPU Xeon Gold 6248R 3.0 GHz, 64 GB, NVMe 100 GB, Ubuntu 24.04, Serverspace location ds1.
The tool itself orders 16 cores and 32 GB: memory never was the limit (see below).

| What | Time |
|---|---|
| Order to Active | 25 s |
| First setup, default Ubuntu mirror | 338 s |
| Postgres with pgvector and Redis | 10 s |
| Frontend `npm ci` | 5-8 s |

Price of that size: about 198 KZT, 35 RUB per hour by the tariff; 32.6 KZT per 10 minutes left the balance.

## Checks

| What | Local host, 8 cores | Rented, 16 cores |
|---|---|---|
| Frontend, full check | 17-20 min when quiet | 10.5 min, 5 GB of memory |
| Backend, unit suite, one after another | about 30 min | still running after 18 min with three at once |
| Backend, unit suite in 10 parts | not tried | 8.5 min while three more suites and a frontend build ran beside it |
| Backend, unit suite in 12 parts | not tried | 6.5 and 6.8 min |

These are durations, not green results: in these runs a few tests failed, mostly tests with a time limit
when every core was busy. That is why the tool repeats failed files alone and runs speed tests last.

## Load with everything at once

14 test processes and one build: CPU 99 %, memory 13-14 GB of 64, disk 15 GB of 98.
Conclusion: cores are the limit, 32 GB is enough.

One core: the same arithmetic loop took 22 s on the rented server and 32 s on the local host, both under load.

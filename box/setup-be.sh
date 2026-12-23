#!/usr/bin/env bash
# Extra packages for the backend check (root, on the box), and one Postgres cluster plus one
# Redis per test part. The clusters trust every local connection, so who may connect is
# decided here: their unix sockets are closed, and their TCP ports (and the Redis ports) are
# open only to root and to the unix user of the run that holds the backend lock. Clusters are created here, one after another: creating ten at the
# start of a run printed warnings and could fail for one of them.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=180 install -y -qq postgresql-16-pgvector python3-pytest redis-server >/dev/null
sed -ri 's/^#?max_connections.*/max_connections = 400/; s/^#?shared_buffers.*/shared_buffers = 4GB/; s/^#?fsync.*/fsync = off/; s/^#?synchronous_commit.*/synchronous_commit = off/; s/^#?full_page_writes.*/full_page_writes = off/' /etc/postgresql/16/main/postgresql.conf
systemctl restart postgresql redis-server
su - postgres -c "psql -qc \"ALTER USER postgres PASSWORD 'box'\""
t0=$(date +%s)
for slot in $(seq 11 20); do
  pg=$((5440 + slot)) redis=$((6400 + slot))
  if ! pg_lsclusters -h | grep -q " slot$slot "; then
    pg_createcluster -p "$pg" 16 "slot$slot" -- -A trust >/dev/null
    printf "max_connections=200\nshared_buffers=512MB\nfsync=off\nsynchronous_commit=off\nfull_page_writes=off\nunix_socket_permissions=0700\n" >> "/etc/postgresql/16/slot$slot/postgresql.conf"
    pg_ctlcluster 16 "slot$slot" start
  fi
  redis-cli -p "$redis" ping >/dev/null 2>&1 || redis-server --port "$redis" --bind 127.0.0.1 --save "" --daemonize yes >/dev/null
done
echo "clusters $(( $(date +%s) - t0 ))s"
# Ports 5451-5460 (Postgres) and 6411-6420 (Redis) of the parts: a connection from a unix user
# that is neither root nor in the set `allowed` is refused. check-backend-full.sh puts the user
# of its run into the set while it holds the lock; run.sh takes it out when the run ends.
nft add table inet bbdb
nft 'add set inet bbdb allowed { typeof meta skuid; }'
nft 'add chain inet bbdb out { type filter hook output priority 0; }'
nft 'add rule inet bbdb out oifname "lo" tcp dport { 5451-5460, 6411-6420 } meta skuid != 0 meta skuid != @allowed reject with tcp reset'
echo be-ready

#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
if [ ! -e .env ]; then
    : "${1:?Usage: setup.sh coordinator-hostname absolute-data-dir absolute-source-dir}"
    : "${2:?Missing data directory}" "${3:?Missing source directory}"
    python3 - "$1" "$2" "$3" <<'PY'
import os,re,secrets,sys
from pathlib import Path
host,data,source=sys.argv[1:]
assert re.fullmatch(r"[A-Za-z0-9.-]+",host)
d,s=Path(data).resolve(),Path(source).resolve()
assert Path(data).is_absolute() and Path(source).is_absolute() and s.is_dir()
assert d!=s and not s.is_relative_to(d) and not d.is_relative_to(s)
assert all(re.fullmatch(r"[/A-Za-z0-9_.-]+",str(x)) for x in (d,s)), "Use simple absolute mount paths"
d.mkdir(parents=True,exist_ok=True)
cfg=dict(FARM_HOST=host,DATA_DIR=str(d),SOURCE_DIR=str(s))
for key in ("POSTGRES_PASSWORD","ADMIN_SECRET","WORKER_SECRET","ENROLL_SECRET"): cfg[key]=secrets.token_hex(32)
with open(".env","x") as f:
    for key,value in cfg.items(): print(f"{key}={value}",file=f)
PY
fi
docker compose up -d --build
n=0
until docker compose cp tls:/data/caddy/pki/authorities/local/root.crt farm-ca.crt; do
    n=$((n+1)); [ "$n" -lt 30 ] || exit 1; sleep 2
done
python3 - <<'PY'
import json
from pathlib import Path
cfg=dict(line.strip().split("=",1) for line in Path(".env").read_text().splitlines() if "=" in line)
p=Path("enrollment.json")
p.write_text(json.dumps(dict(coordinator="https://"+cfg["FARM_HOST"],enroll_secret=cfg["ENROLL_SECRET"])))
print("Worker kit: enrollment.json + farm-ca.crt. Admin password: ADMIN_SECRET in deploy/.env.")
PY
if [ ! -e release-signing.key ]; then
    docker compose run --rm --no-deps -T -v "$PWD:/setup" api python -m farm.releases keygen /setup/release-signing.key /setup/update-public.key
fi

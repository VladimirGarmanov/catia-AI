#!/bin/sh
# Copy one partition from a finished snapshot. Retries are safe.
set -eu
: "${1:?Usage: vega-transfer.sh snapshot/partition ssh-alias absolute-project-dir}"
: "${2:?Set an approved transfer host in ~/.ssh/config}" "${3:?Set persistent project storage}"
case "$2" in -*|*[!A-Za-z0-9_.@-]*) exit 2;; esac
case "$3" in /*) ;; *) exit 2;; esac
case "$3" in *[!A-Za-z0-9/_.-]*) exit 2;; esac
part=$(basename "$1")
case "$part" in train|test|test_only|validation|reference|holdout_matches) ;; *) echo 'Use a partition directory from a finished snapshot' >&2; exit 2;; esac
test -d "$1"
index="$1/../snapshot.json"
test -f "$index"
index_hash=$(python3 - "$index" "$1" <<'PYHASH'
import hashlib,json,sys
from pathlib import Path
index,folder=map(Path,sys.argv[1:])
manifest=json.loads(index.read_bytes())
assert manifest["format"]==1
expected={r["sha256"]+".tar":r["bytes"] for r in manifest["partitions"][folder.name]}
actual={p.name:p.stat().st_size for p in folder.glob("*.tar")}
if actual!=expected: raise SystemExit("Partition contents differ from snapshot.json")
print(hashlib.sha256(index.read_bytes()).hexdigest())
PYHASH
)
ssh "$2" "mkdir -p '$3/.incoming'"
rsync --partial -- "$index" "$2:$3/.incoming/$index_hash.json"
ssh "$2" "cd '$3' && echo '$index_hash  .incoming/$index_hash.json' | sha256sum -c - && (ln '.incoming/$index_hash.json' snapshot.json || echo '$index_hash  snapshot.json' | sha256sum -c -)"
dest="$3/$part"
for file in "$1"/*.tar; do
    test -f "$file" || continue
    base=$(basename "$file")
    hash=${base%.tar}
    case "$hash" in *[!a-f0-9]*) exit 2;; esac
    test "${#hash}" -eq 64
    ssh "$2" "mkdir -p '$dest/.incoming'"
    rsync --partial -- "$file" "$2:$dest/.incoming/$base"
    ssh "$2" "cd '$dest' && echo '$hash  .incoming/$base' | sha256sum -c - && (ln '.incoming/$base' '$base' || echo '$hash  $base' | sha256sum -c -) && unlink '.incoming/$base'"
done

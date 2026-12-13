#!/bin/bash
# Run as the owner of the two checkouts, between builds.
set -euo pipefail
mountpoint -q /mnt/nod
root=/mnt/nod/geofabrik
garmin=/mnt/nod/garmin_dev
river=/mnt/nod/river-range/git
cd "$root/git"
command -v osmium >/dev/null
/usr/bin/python3 -c 'import yaml; from osgeo import ogr'
repo=${1:-}
if [[ -z "$repo" ]]; then
    for candidate in "$garmin" "$garmin"/* "$garmin"/.[!.]*; do
        [[ -f "$candidate/uralla_build/source.py" && -e "$candidate/.git" ]] || continue
        if [[ -n "$repo" ]]; then echo "Несколько копий Garmin. Укажите путь аргументом." >&2; exit 1; fi
        repo=$candidate
    done
fi
if [[ -z "$repo" || ! -f "$repo/config/source-downloads.yaml" ]]; then
    echo "Не нашёл Git OSM-Topo. Передайте путь к репозиторию аргументом." >&2
    exit 1
fi
for pair in "$repo:OSM-Topo" "$river:river-range"; do
    dir=${pair%:*}
    name=${pair##*:}
    remote=$(git -C "$dir" remote get-url origin)
    case "${remote%.git}" in
        "https://github.com/uralla/$name"|"git@github.com:uralla/$name") ;;
        *) echo "Проверьте origin в $dir" >&2; exit 1;;
    esac
    [[ $(git -C "$dir" branch --show-current) == main ]] || { echo "Проверьте ветку $dir"; exit 1; }
done
# Same exclusion as Garmin/River Range. No service is stopped or started.
state=$(/usr/bin/python3 - "$garmin/host.yaml" <<'PY'
import sys,yaml
from pathlib import Path
folder=Path(yaml.safe_load(Path(sys.argv[1]).read_text())["paths"]["work_root"])
if not folder.is_absolute():
    raise ValueError("Нужен абсолютный work_root")
print(folder / "state")
PY
)
test -f "$state/pipeline.lock"
exec 9<"$state/pipeline.lock"
flock -n -x 9 || { echo "Идёт сборка. Повторите позже."; exit 1; }
git -C "$repo" pull --ff-only origin main
git -C "$river" pull --ff-only origin main
grep -q 'def shared_source' "$repo/uralla_build/source.py"
grep -q 'def shared_russia' "$river/backend/jobs.py"
/usr/bin/python3 -m unittest -q test_sources
/usr/bin/python3 sources.py import-garmin "$repo" --input "$garmin/input"
/usr/bin/python3 sources.py status
touch "$root/enabled"
echo "Общий кэш включён. Garmin: $repo"

"""One Geofabrik cache for Linux builds. Python 3.11+, osmium-tool."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

ROOT = Path("/mnt/nod/geofabrik")
BASE = "https://download.geofabrik.de/"
RU = BASE + "russia-latest.osm.pbf"


def canonical(url):
    if not re.fullmatch(r"https://download\.geofabrik\.de/(?:[a-z0-9_-]+/)*[a-z0-9_-]+-latest\.osm\.pbf", url):
        raise ValueError(f"Недопустимый URL Geofabrik {url}")
    return RU if url == BASE + "russia/russia-latest.osm.pbf" else url


def key(url):
    return canonical(url)[len(BASE):-len("-latest.osm.pbf")].replace("/", "+")


def atomic(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "record"
        staged.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        staged.replace(path)


def read(path):
    return json.loads(path.read_text()) if path.exists() else {}


def link(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        raise ValueError(f"Путь уже является символьной ссылкой: {dest}")
    if dest.exists() and dest.samefile(src):
        return
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "pbf"
        try:
            os.link(src, stage)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            shutil.copy2(src, stage)
        stage.replace(dest)


def fingerprint(path):
    st = path.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def inspect(path):
    before = fingerprint(path)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "md5").hexdigest()
    info = subprocess.check_output(["osmium", "fileinfo", "-j", str(path)], text=True)
    stamp = json.loads(info)["header"]["option"]["osmosis_replication_timestamp"]
    datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    if before != fingerprint(path):
        raise ValueError("PBF изменился при проверке")
    return dict(md5=digest, timestamp=stamp, stat=before, size=before[2])


def remote(url):
    with urlopen(Request(url + ".md5", headers={"Cache-Control": "no-cache"}), timeout=30) as resp:
        line = resp.read(512).decode().strip()
    if not re.fullmatch(r"[a-fA-F0-9]{32}(?:\s+\S+)?", line):
        raise ValueError("Некорректная контрольная сумма Geofabrik")
    return line[:32].lower()


def download(url, path):
    with urlopen(url, timeout=300) as resp, path.open("xb") as out:
        shutil.copyfileobj(resp, out, 1024 * 1024)
        out.flush()
        os.fsync(out.fileno())


@contextmanager
def locked(root, name):
    if root.is_relative_to("/mnt/nod") and not os.path.ismount("/mnt/nod"):
        raise OSError("NOD не смонтирован")
    for folder in ("input", "metadata", "locks", "tmp"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    with (root / "locks" / name).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def ensure(root, url, pin=None, seed=None, import_only=False):
    url = canonical(url)
    name = key(url)
    target = root / "input" / (name + "-latest.osm.pbf")
    record = root / "metadata" / (name + ".json")
    with locked(root, name):
        old = read(record)
        state = dict(url=url, action="checking", started=time.time())
        log = root / "metadata" / (name + ".status")
        atomic(log, state)
        try:
            if old and old.get("url") != url:
                raise ValueError("Конфликт имён источников")
            if target.is_file() and old.get("stat") != fingerprint(target):
                old = dict(inspect(target), url=url)
            if not target.is_file():
                old = {}
            if not old and seed and seed.is_file():
                if seed.is_symlink():
                    raise ValueError(f"Проверьте ссылку {seed}")
                old = dict(inspect(seed), url=url, imported=time.time())
                link(seed, target)
                old["stat"] = fingerprint(target)
                atomic(record, old)
            if import_only:
                if not old:
                    raise FileNotFoundError(seed)
                action = "local"
            else:
                expected = remote(url)
                action = "reused"
                if old.get("md5") != expected:
                    atomic(log, dict(state, action="downloading"))
                    with tempfile.TemporaryDirectory(dir=root / "tmp") as tmp:
                        stage = Path(tmp) / "source.osm.pbf"
                        download(url, stage)
                        info = inspect(stage)
                        if info["md5"] != expected:
                            raise ValueError("MD5 не совпадает. Повторите после обновления Geofabrik")
                        if old and info["timestamp"] < old["timestamp"]:
                            raise ValueError("Сервер предлагает более старый снимок")
                        stage.replace(target)
                        action = "updated" if old else "downloaded"
                        old = dict(info, url=url)
                old["checked"] = time.time()
            atomic(record, old)
            if pin:
                link(target, pin)
            atomic(log, dict(state, action=action, finished=time.time()))
            return dict(old, path=str(pin or target), action=action)
        except Exception as exc:
            atomic(log, dict(state, action="error", error=str(exc), finished=time.time()))
            raise


def status(root):
    for path in sorted((root / "metadata").glob("*.status")):
        event = read(path)
        row = read(path.with_suffix(".json"))
        with (root / "locks" / path.stem).open("r") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                if event["action"] in ("checking", "downloading"):
                    event["action"] = "interrupted"
            except BlockingIOError:
                pass
        checked = datetime.fromtimestamp(row["checked"], timezone.utc).isoformat(timespec="minutes") if row.get("checked") else "—"
        print(path.stem, row.get("timestamp", "—"), f"{row.get('size', 0)/2**30:.2f} GiB",
              "проверка", checked, event["action"], event.get("error", ""))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=ROOT)
    sub = parser.add_subparsers(dest="action", required=True)
    get = sub.add_parser("get")
    get.add_argument("url")
    get.add_argument("--pin", type=Path)
    get.add_argument("--seed", type=Path)
    sub.add_parser("status")
    migrate = sub.add_parser("import-garmin")
    migrate.add_argument("repo", type=Path)
    migrate.add_argument("--input", type=Path)
    args = parser.parse_args()
    if args.action == "status":
        status(args.root)
    elif args.action == "get":
        print(json.dumps(ensure(args.root, args.url, args.pin, args.seed)))
    else:
        import yaml
        config = args.repo / "config"
        rules = yaml.safe_load((config / "source-downloads.yaml").read_text())["sources"]
        maps = yaml.safe_load((config / "maps.yaml").read_text())["sources"]
        for name, rule in rules.items():
            path = Path(maps[name]["path"])
            src = (args.input or args.repo / "input") / path.name
            if src.is_file():
                print(name, ensure(args.root, rule["url"], seed=src, import_only=True)["timestamp"], flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Geofabrik: {error}. Свежесть не подтверждена, сборка остановлена.")

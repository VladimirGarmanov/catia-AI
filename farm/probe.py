"""Dataset probe: random parts from every dataset through the converter and through CATIA.

    ./start-boss.command probe            download samples, convert, open the probe panel
    ./start-boss.command probe --per 50   more parts per dataset
    ./start-boss.command probe report     per-dataset table once machines built them

The probe is its own campaign (~/CATIA-Farm/probe) so it never mixes with real data.
Datasets without a direct download are sampled from ~/CATIA-Farm/probe/manual/<dataset>/
when their files are put there by hand.
"""

import argparse
import io
import json
import random
import shutil
import subprocess
import sys
import tarfile
import zipfile
from collections import defaultdict
from pathlib import Path

import httpx

LICENSE = "probe sample; the dataset authors' terms apply"
DEEPCAD_TAR = "http://www.cs.columbia.edu/cg/deepcad/data.tar"
FUSION_ZIP = (
    "https://fusion-360-gallery-dataset.s3.us-west-2.amazonaws.com/reconstruction/r1.0.1/r1.0.1.zip"
)
ZERO_REPO = "ADSKAILab/Zero-To-CAD-1m"
# Probe scale for DeepCAD's normalised coordinates. Both CATIA and the independent replay
# use it, so the comparison is fair; the real campaign must choose a verified value.
DEEPCAD_MM_PER_UNIT = 100.0
# Hand-placed datasets: file suffixes and required options (see CAPABILITIES.md).
MANUAL = {
    "cadfs": ([".fs"], {}),
    "histcad": ([".json"], {}),
    "cadparser": ([".json"], None),  # needs mm_per_unit and rotation_axes: options.json
    "whucad": ([".h5"], None),
    "futurecad": ([".json"], {}),
    "nist": ([".step", ".stp"], {}),
    "abc": ([".step", ".stp"], {}),
}


class RangeFile(io.RawIOBase):
    """Seekable read-only view of a remote file through HTTP Range requests.

    zipfile reads the central directory at the end and then only the members it is
    asked for, so a few parts come out of a multi-gigabyte ZIP without downloading it.
    """

    def __init__(self, url, client):
        self.url, self.client, self.pos = url, client, 0
        r = client.head(url, follow_redirects=True)
        r.raise_for_status()
        self.size = int(r.headers["content-length"])

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        self.pos = {0: offset, 1: self.pos + offset, 2: self.size + offset}[whence]
        return self.pos

    def readinto(self, buffer):
        if self.pos >= self.size or not len(buffer):
            return 0
        end = min(self.size, self.pos + len(buffer)) - 1
        r = self.client.get(self.url, headers={"Range": f"bytes={self.pos}-{end}"},
                            follow_redirects=True)
        r.raise_for_status()
        data = r.content
        if r.status_code == 200:  # server ignored Range
            data = data[self.pos : end + 1]
        buffer[: len(data)] = data
        self.pos += len(data)
        return len(data)


def remote_zip(url, client):
    return zipfile.ZipFile(io.BufferedReader(RangeFile(url, client), buffer_size=1 << 20))


def download(url, dest, client, say):
    if dest.is_file():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".partial")
    with client.stream("GET", url, follow_redirects=True) as r, part.open("wb") as f:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        got = 0
        for chunk in r.iter_bytes(1 << 20):
            f.write(chunk)
            got += len(chunk)
            if total and got % (50 << 20) < (1 << 20):
                say(f"  {dest.name}: {got >> 20} / {total >> 20} МБ")
    part.replace(dest)
    return dest


# --- automatic samplers: each returns importer rows -------------------------------------


def deepcad(root, per, rng, client, say):
    tar = download(DEEPCAD_TAR, root / "cache" / "deepcad-data.tar", client, say)
    # data.tar holds data/cad_json.tar.gz: stream it once, keep a reservoir of small JSONs.
    picked, seen = [], 0
    with tarfile.open(tar) as outer:
        inner = outer.extractfile(outer.getmember("data/cad_json.tar.gz"))
        with tarfile.open(fileobj=inner, mode="r|gz") as t:
            for m in t:
                if not (m.isfile() and m.name.endswith(".json")):
                    continue
                seen += 1
                slot = len(picked) if len(picked) < per else rng.randrange(seen)
                if slot < per:
                    entry = (Path(m.name).name, t.extractfile(m).read())
                    if slot == len(picked):
                        picked.append(entry)
                    else:
                        picked[slot] = entry
    out = root / "deepcad"
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, data in picked:
        dest = out / name
        dest.write_bytes(data)
        rows.append(dict(dataset="deepcad", id=dest.stem, source=str(dest),
                         options=dict(mm_per_unit=DEEPCAD_MM_PER_UNIT,
                                      reference_mode="independent_replay")))
    say(f"  выбрано {len(rows)} из {seen}")
    return rows


def fusion(root, per, rng, client, say):
    z = remote_zip(FUSION_ZIP, client)
    files = {Path(n).name: n for n in z.namelist() if not n.endswith("/")}
    designs = [n for n in files if n.endswith(".json") and n[:-5] + ".step" in files]
    out = root / "fusion"
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for name in rng.sample(designs, min(per, len(designs))):
        stem = name[:-5]
        for suffix in (".json", ".step"):
            (out / (stem + suffix)).write_bytes(z.read(files[stem + suffix]))
        rows.append(dict(dataset="fusion", id=stem, source=str(out / name),
                         reference=str(out / (stem + ".step"))))
    return rows


def zero(root, per, rng, client, say):
    if not shutil.which("docker"):
        raise RuntimeError("для Zero на макбуке нужен Docker Desktop (код CadQuery выполняется в контейнере)")
    tree = client.get(f"https://huggingface.co/api/datasets/{ZERO_REPO}/tree/main/data/test").json()
    shards = sorted((e for e in tree if e["path"].endswith(".parquet")), key=lambda e: e["size"])
    shard = rng.choice(shards[:5])
    folder = root / "cache" / "zero"
    download(f"https://huggingface.co/datasets/{ZERO_REPO}/resolve/main/{shard['path']}",
             folder / Path(shard["path"]).name, client, say)
    image = "cadfarm-cq:1"
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        say("  собираю контейнер CadQuery (один раз)")
        code = Path(__file__).resolve().parent.parent
        subprocess.run(["docker", "build", "-t", image, "-f", str(code / "tools/CadQuery.Dockerfile"),
                        str(code)], check=True)
    prepared = root / "zero-prepared"
    shutil.rmtree(prepared, ignore_errors=True)
    subprocess.run([sys.executable, "-m", "farm.parquet", "zero", str(folder), str(prepared),
                    "--split", "test_only", "--license", LICENSE, "--count", str(per),
                    "--seed", f"probe-{rng.random()}", "--image", image], check=True)
    from .catalog import records

    return list(records(prepared / "records.jsonl"))


AUTO = {"deepcad": deepcad, "fusion": fusion, "zero": zero}


def manual(root, dataset, per, rng):
    folder = root / "manual" / dataset
    if not folder.is_dir():
        return None
    suffixes, options = MANUAL[dataset]
    if options is None:
        path = folder / "options.json"
        if not path.is_file():
            raise RuntimeError(f"для {dataset} положите options.json с mm_per_unit (см. CAPABILITIES.md)")
        options = json.loads(path.read_text(encoding="utf8"))
    from .catalog import manifest, records

    listing = root / f"{dataset}-manifest.jsonl"
    listing.unlink(missing_ok=True)
    manifest(folder, dataset, listing, LICENSE, "test_only", folder, suffixes, options)
    rows = list(records(listing))
    return rng.sample(rows, min(per, len(rows)))


# --- commands ------------------------------------------------------------------------


def prepare(root, per, only, seed, say):
    from .catalog import ingest

    rng = random.Random(seed)
    results = {}
    client = httpx.Client(timeout=httpx.Timeout(120, connect=15))
    for dataset in [*AUTO, *MANUAL]:
        if only and dataset not in only:
            continue
        say(f"⏺ {dataset}")
        try:
            if dataset in AUTO:
                rows = AUTO[dataset](root, per, rng, client, say)
            else:
                rows = manual(root, dataset, per, rng)
                if rows is None:
                    results[dataset] = f"пропущен: нет автоскачивания, положите файлы в {root / 'manual' / dataset}"
                    say("  " + results[dataset])
                    continue
        except Exception as e:  # one dataset must not stop the others
            results[dataset] = f"не скачался: {e}"
            say("  " + results[dataset])
            continue
        for row in rows:
            row.setdefault("license", LICENSE)
            row["split"] = "test_only"
            ingest(row, "probe")
        results[dataset] = f"{len(rows)} деталей импортировано"
        say("  " + results[dataset])
    return results


def table():
    from . import queue as q

    with q.db() as c:
        rows = c.execute("""SELECT j.dataset, j.status, j.reason, j.plan_hash IS NOT NULL AS converted
            FROM jobs j JOIN pilot_members p ON p.job=j.id WHERE p.pilot='probe'""").fetchall()
    stats = defaultdict(lambda: defaultdict(int))
    reasons = defaultdict(lambda: defaultdict(int))
    for r in rows:
        s = stats[r["dataset"]]
        s["sampled"] += 1
        s["converted"] += r["converted"]
        if not r["converted"]:
            reasons[r["dataset"]]["конвертер: " + (r["reason"] or "?")] += 1
        elif r["status"] == "done":
            s["built"] += 1
        elif r["status"] == "failed":
            s["catia_failed"] += 1
            reasons[r["dataset"]]["CATIA: " + (r["reason"] or "?")] += 1
        elif r["status"] == "skipped":
            s["duplicates"] += 1
        else:
            s["waiting"] += 1
    return stats, reasons


def print_report():
    from rich.console import Console
    from rich.table import Table

    from .look import BAD, CORAL, DIM, OK, SAND, frame

    stats, reasons = table()
    t = Table(box=None, header_style=DIM, padding=(0, 2))
    for col in ("датасет", "взято", "план", "готово", "CATIA ✗", "ждёт", "дубли", "успех"):
        t.add_column(col, justify="left" if col == "датасет" else "right", no_wrap=True)
    for name in sorted(stats):
        s = stats[name]
        tried = s["built"] + s["catia_failed"]
        rate = f"{100 * s['built'] / s['sampled']:.0f}%" if s["sampled"] else "—"
        t.add_row(f"[bold {SAND}]{name}", str(s["sampled"]), str(s["converted"]),
                  f"[{OK}]{s['built']}", f"[{BAD}]{s['catia_failed']}",
                  f"[{DIM}]{s['waiting']}", f"[{DIM}]{s['duplicates']}",
                  f"[{CORAL}]{rate}" if tried == s["converted"] - s["duplicates"] else f"[{DIM}]{rate}…")
    console = Console()
    console.print(frame(t if stats else "[dim]проба ещё не запускалась", "проба датасетов"))
    for name in sorted(reasons):
        lines = "\n".join(f"[{BAD}]{n:>4}[/] {why}" for why, n in
                          sorted(reasons[name].items(), key=lambda kv: -kv[1])[:6])
        console.print(frame(lines, f"почему не вышло · {name}"))


def boss_main(argv, home):
    """Runs after boss.environment() was pointed at the probe campaign in `home`."""
    from . import queue as q
    from .boss import serve

    p = argparse.ArgumentParser(prog="start-boss.command probe")
    p.add_argument("command", nargs="?", choices=["report"])
    p.add_argument("--per", type=int, default=20, help="parts per dataset")
    p.add_argument("--only", help="comma-separated datasets, e.g. deepcad,fusion")
    p.add_argument("--seed", default=None)
    a = p.parse_args(argv)
    q.init()
    if a.command == "report":
        return print_report()
    only = set(a.only.split(",")) if a.only else None
    print(f"Проба: по {a.per} случайных деталей из каждого датасета → {home}")
    prepare(home / "sources", a.per, only, a.seed, print)
    print_report()
    print("\nОткрываю панель пробы. Подключённые машины начнут строить эти детали.")
    print("Когда закончат: q, затем ./start-boss.command probe report")
    serve()

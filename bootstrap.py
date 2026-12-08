"""Stable launcher on a school computer. Started at logon by the 'CATIA Farm' task.

It runs the current code version and restarts it after an update (exit code 3) or a
crash. When requirements-worker.txt changes, dependencies are installed first.
Layout: <root>/app/<version>/, <root>/current, <root>/venv, <root>/worker.json.
"""

import hashlib
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UPDATED = 3


def current():
    marker = ROOT / "current"
    name = marker.read_text(encoding="utf8").strip() if marker.exists() else ""
    return ROOT / "app" / name if name else None


def dependencies(code):
    req = code / "requirements-worker.txt"
    digest = hashlib.sha256(req.read_bytes()).hexdigest()
    stamp = ROOT / "venv" / "requirements.sha256"
    if stamp.exists() and stamp.read_text().strip() == digest:
        return
    print("Устанавливаю зависимости новой версии…", flush=True)
    subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-q",
                    "-r", str(req)], check=True)
    stamp.write_text(digest)


def main():
    while True:
        code = current()
        if not code or not (code / "farm").is_dir():
            print("Нет установленной версии фермы. Запустите ПОДКЛЮЧИТЬ.cmd ещё раз.", flush=True)
            time.sleep(60)
            continue
        try:
            dependencies(code)
        except subprocess.CalledProcessError:
            print("Не удалось установить зависимости, повтор через минуту.", flush=True)
            time.sleep(60)
            continue
        rc = subprocess.run([sys.executable, "-m", "farm.agent", str(ROOT)], cwd=code).returncode
        if rc != UPDATED:
            print(f"Ферма остановилась (код {rc}), перезапуск через 10 секунд…", flush=True)
            time.sleep(10)


if __name__ == "__main__":
    main()

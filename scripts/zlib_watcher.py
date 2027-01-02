#!/usr/bin/env python3
"""zlib_watcher.py - host-side retrieval for shelfmark Z-Library downloads.

flaresolverr's browser downloads Z-Library files into its container-internal
/app/Downloads. shelfmark cannot reach that volume, so this host-side watcher:

  1. polls flaresolverr /app/Downloads every POLL seconds (docker exec ls),
  2. for each NEW completed book file (stable size across 2 polls, known
     extension, min size, magic-bytes validated),
  3. docker cp's it to a staging dir, verifies size + sha256, dedupes by hash,
  4. moves it into /mnt/storage/media/books/books (Kavita library root),
  5. removes the source copy inside flaresolverr only after the destination
     is verified (proven extract_and_move pattern from /config/zlib_sherpa.py),
  6. records every processed hash in ledger.json (survives restarts).

Existing files at startup are baselined as 'seen' and never moved.
Never deletes anything that failed validation; logs and skips it.
No credentials are read or logged.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

CONTAINER = "flaresolverr"
SRC_DIR = "/app/Downloads"
DEST_DIR = "/mnt/storage/media/books/books"
STATE_DIR = Path(os.path.expanduser("~/zlib-watcher"))
LEDGER = STATE_DIR / "ledger.json"
LOG = STATE_DIR / "watcher.log"
POLL = int(os.environ.get("ZLIB_WATCH_POLL", "30"))
MIN_SIZE = 10 * 1024
EXTENSIONS = {".epub", ".pdf", ".mobi", ".azw3", ".djvu", ".cbz", ".cbr", ".fb2", ".txt"}

LS_RE = re.compile(
    r"^(\S+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\d+)\s+(\w{3}\s+\d{1,2}\s+[\d:]+)\s+(.+)$"
)


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with LOG.open("a") as f:
            f.write(line + "\n")
            if f.tell() > 1_000_000:  # crude rotation
                f.close()
                LOG.rename(STATE_DIR / "watcher.log.1")
    except OSError:
        pass


def docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["sudo", "docker", *args],
                          capture_output=True, text=True, timeout=timeout)


def load_ledger() -> dict:
    if LEDGER.exists():
        try:
            return json.loads(LEDGER.read_text())
        except (json.JSONDecodeError, OSError) as e:
            log(f"ledger unreadable ({e}); starting fresh but keeping file")
    return {"files": {}, "seen": {}}


def save_ledger(led: dict) -> None:
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(led, indent=1))
    tmp.replace(LEDGER)


def list_remote() -> dict[str, tuple[int, str]]:
    """name -> (size, mtime string) via docker exec ls -la."""
    r = docker("exec", CONTAINER, "ls", "-la", SRC_DIR, timeout=60)
    if r.returncode != 0:
        log(f"ls failed rc={r.returncode}: {r.stderr.strip()[:200]}")
        return {}
    out: dict[str, tuple[int, str]] = {}
    for line in r.stdout.splitlines()[1:]:
        m = LS_RE.match(line)
        if not m:
            continue
        perms, size, mtime, name = m.group(1), m.group(5), m.group(6), m.group(7)
        if not perms.startswith("-"):
            continue
        if name in (".", ".."):
            continue
        out[name] = (int(size), mtime)
    return out


def magic_ok(name: str, path: Path) -> bool:
    ext = Path(name).suffix.lower()
    with path.open("rb") as f:
        head = f.read(1024)
    if ext in (".epub", ".azw3", ".cbz", ".cbr"):
        return head[:2] == b"PK"
    if ext == ".pdf":
        return head[:4] == b"%PDF"
    if ext == ".mobi":
        f2 = path.open("rb")
        f2.seek(60)
        tag = f2.read(4)
        f2.close()
        return tag == b"MOBI"
    if ext == ".djvu":
        return head[:4] == b"DJVM"
    if ext in (".fb2", ".txt"):
        return True  # text formats; size gate is the guard
    return False


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def dedupe_target(name: str) -> Path:
    """Avoid clobbering: append ' (n)' before extension if name exists."""
    dest = DEST_DIR and Path(DEST_DIR) / name
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    for i in range(1, 100):
        cand = dest.with_name(f"{stem} ({i}){suffix}")
        if not cand.exists():
            return cand
    return dest.with_name(f"{stem} ({int(time.time())}){suffix}")


def process(name: str, size: int, led: dict) -> None:
    ext = Path(name).suffix.lower()
    if ext not in EXTENSIONS or size < MIN_SIZE:
        led["seen"][name] = {"skipped": f"ext/size {ext} {size}", "ts": now()}
        return

    staging = STATE_DIR / "staging"
    staging.mkdir(parents=True, exist_ok=True)
    stage_path = staging / name

    r = docker("cp", f"{CONTAINER}:{SRC_DIR}/{name}", str(stage_path), timeout=300)
    if r.returncode != 0:
        log(f"docker cp failed for {name!r}: {r.stderr.strip()[:200]}")
        return
    staged_size = stage_path.stat().st_size
    if staged_size != size:
        log(f"SIZE MISMATCH {name!r}: remote {size} staged {staged_size}; keeping for next poll")
        stage_path.unlink(missing_ok=True)
        return
    if not magic_ok(name, stage_path):
        log(f"MAGIC FAIL {name!r} ({staged_size} B); left in flaresolverr, will retry")
        stage_path.unlink(missing_ok=True)
        led["seen"][name] = {"skipped": "magic-fail", "ts": now()}
        return

    digest = sha256_of(stage_path)
    if digest in led["files"]:
        log(f"DUP {name!r} sha256={digest[:12]} already delivered as {led['files'][digest]}; removing source copy")
        stage_path.unlink(missing_ok=True)
        docker("exec", CONTAINER, "rm", "-f", f"{SRC_DIR}/{name}", timeout=60)
        led["seen"][name] = {"dup_of": led["files"][digest], "ts": now()}
        return

    dest = dedupe_target(name)
    shutil.move(str(stage_path), str(dest))
    verify_size = dest.stat().st_size
    if verify_size != size:
        log(f"POST-MOVE VERIFY FAIL {name!r}: {verify_size} != {size}; QUARANTINING dest copy")
        dest.rename(dest.with_suffix(dest.suffix + ".quarantined"))
        return

    docker("exec", CONTAINER, "rm", "-f", f"{SRC_DIR}/{name}", timeout=60)
    led["files"][digest] = str(dest)
    led["seen"][name] = {"delivered": str(dest), "ts": now()}
    log(f"DELIVERED {name!r} {size} B sha256={digest[:12]} -> {dest}")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def seed_library_hashes(led: dict) -> int:
    """Hash existing library files once so pre-shelved books are never re-delivered."""
    dest = Path(DEST_DIR)
    if not dest.is_dir():
        return 0
    added = 0
    for p in dest.rglob("*"):
        if not p.is_file():
            continue
        try:
            digest = sha256_of(p)
        except OSError:
            continue
        if digest not in led["files"]:
            led["files"][digest] = str(p)
            added += 1
    return added


def main() -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log(f"watcher start (poll={POLL}s, dest={DEST_DIR})")
    led = load_ledger()
    seeded = seed_library_hashes(led)
    if seeded:
        save_ledger(led)
        log(f"seeded dedupe index with {seeded} existing library file(s)")

    first = True
    while True:
        try:
            remote = list_remote()
            for name, (size, mtime) in remote.items():
                entry = led["seen"].get(name)
                if entry and (entry.get("delivered") or entry.get("baselined")):
                    continue
                if first:
                    if not entry:
                        led["seen"][name] = {"baselined": True, "ts": now()}
                    continue
                if entry and entry.get("skipped") and not entry.get("retry"):
                    # allow a retry after 10 minutes (e.g. partial download finished)
                    ts = entry.get("ts")
                    age = 1e9
                    if ts:
                        try:
                            age = time.time() - time.mktime(
                                time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
                        except ValueError:
                            age = 1e9
                    if age < 600:
                        continue
                    entry["retry"] = True
                # stability: require name+size+mtime unchanged across a short re-list
                time.sleep(2)
                again = list_remote().get(name)
                if again is None:
                    continue  # file vanished; nothing to do
                if again != (size, mtime):
                    continue  # still being written
                process(name, size, led)
            if first:
                save_ledger(led)
                log(f"baseline: {len(remote)} existing file(s) recorded, not moved")
                first = False
            else:
                save_ledger(led)
        except subprocess.TimeoutExpired as e:
            log(f"timeout: {e}")
        except Exception as e:  # noqa: BLE001 - watcher must not die on one bad cycle
            log(f"cycle error: {type(e).__name__}: {str(e)[:300]}")
        time.sleep(POLL)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("watcher stopped")
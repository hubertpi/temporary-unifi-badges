"""Import and export the custom integration's version 1 lease store."""

import argparse
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from badges import NAME, Store


def legacy_rows(raw):
    source = json.loads(raw)
    if (source.get("version") != 1 or source.get("key") != "temporary_unifi_badges"
            or not isinstance(source.get("data"), dict)):
        raise ValueError("Expected the version 1 temporary_unifi_badges Home Assistant store.")
    rows = []
    for uid, lease in source["data"].items():
        name, deadline, pending = (lease[key] for key in ("name", "deadline", "pending"))
        if (not re.fullmatch(r"[-A-Za-z0-9_]{1,128}", uid)
                or not isinstance(name, str) or not NAME.fullmatch(name)
                or type(deadline) not in (int, float) or not isfinite(deadline) or deadline < 0
                or type(pending) is not bool):
            raise ValueError("The Home Assistant lease store contains an invalid record.")
        rows.append((uid, name, deadline, pending))
    return rows


def import_leases(store, raw):
    rows = legacy_rows(raw)
    digest = hashlib.sha256(raw).hexdigest()
    with store.db:
        store.db.execute("CREATE TABLE IF NOT EXISTS imports (digest TEXT PRIMARY KEY)")
        if store.db.execute("SELECT 1 FROM imports WHERE digest = ?", (digest,)).fetchone():
            return 0
        if store.db.execute("SELECT 1 FROM leases LIMIT 1").fetchone():
            raise ValueError("The add-on already has leases. Resolve the two stores before importing.")
        for uid, name, deadline, pending in rows:
            store.put_lease(uid, name, deadline, pending)
            store.record("import", uid, name, (None, None), None, deadline,
                         "pending" if pending else "confirmed")
        store.db.execute("INSERT INTO imports VALUES (?)", (digest,))
    return len(rows)


def write_leases(store, output):
    leases = {
        uid: {"name": name, "deadline": deadline, "pending": bool(pending)}
        for uid, name, deadline, pending in store.db.execute("SELECT * FROM leases")
    }
    body = {"version": 1, "minor_version": 1, "key": "temporary_unifi_badges", "data": leases}
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as target:
        json.dump(body, target, indent=2)
        target.write("\n")
        target.flush()
        os.fsync(target.fileno())
    os.replace(target.name, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "import", "export", "diagnostics"])
    parser.add_argument("file", type=Path, nargs="?")
    parser.add_argument("--db", type=Path, default=Path("/data/badges.sqlite3"))
    args = parser.parse_args()
    if args.command == "check":
        rows = legacy_rows(args.file.read_bytes())
        print(f"{len(rows)} leases, {sum(row[3] for row in rows)} pending revocations.")
        return
    store = Store(args.db)
    try:
        if args.command == "import":
            print(f"Imported {import_leases(store, args.file.read_bytes())} leases.")
        elif args.command == "export":
            write_leases(store, args.file)
        else:
            pending = store.db.execute(
                "SELECT * FROM leases WHERE pending OR deadline <= unixepoch()")
            history = store.db.execute("SELECT * FROM history ORDER BY id DESC LIMIT 100")
            print(json.dumps({"unresolved": [dict(row) for row in pending],
                              "history": [dict(row) for row in history]}, indent=2))
    finally:
        store.db.close()


if __name__ == "__main__":
    main()

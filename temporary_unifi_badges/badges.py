"""Persistent directory, leases and transaction history."""

import asyncio
from contextlib import suppress
from datetime import date, datetime, time, timedelta
import logging
import re
import sqlite3
from time import time as now

LOG = logging.getLogger(__name__)
NAME = re.compile(r"(contractor|visitor)\s+#?(0*[1-9][0-9]*)", re.I)


class ControllerError(Exception):
    """The controller could not confirm the operation."""


def badge_name(user):
    names = [user.get(key) or "" for key in ("first_name", "last_name")]
    if all(isinstance(name, str) for name in names):
        return NAME.fullmatch(" ".join(names).strip())


def cutoff(last_day, zone):
    return datetime.combine(date.fromisoformat(last_day) + timedelta(days=1),
                            time.min, tzinfo=zone).timestamp()


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = FULL;
            CREATE TABLE IF NOT EXISTS directory (
              id TEXT PRIMARY KEY, name TEXT, kind TEXT, number INTEGER,
              status TEXT, synced REAL
            );
            CREATE TABLE IF NOT EXISTS leases (
              id TEXT PRIMARY KEY, name TEXT, deadline REAL, pending INTEGER
            );
            CREATE TABLE IF NOT EXISTS history (
              id INTEGER PRIMARY KEY, timestamp REAL, action TEXT, badge_id TEXT,
              badge_name TEXT, employee_id TEXT, employee_name TEXT,
              previous_deadline REAL, new_deadline REAL, result TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS scans (id TEXT PRIMARY KEY, consumed REAL);
        """)

    def lease(self, user_id):
        return self.db.execute("SELECT * FROM leases WHERE id = ?", (user_id,)).fetchone()

    def put_lease(self, user_id, name, deadline, pending):
        self.db.execute("INSERT OR REPLACE INTO leases VALUES (?, ?, ?, ?)",
                        (user_id, name, deadline, pending))

    def record(self, action, badge_id, name, employee, previous, new, result, error=None):
        self.db.execute("""
            INSERT INTO history (timestamp, action, badge_id, badge_name, employee_id,
                 employee_name, previous_deadline, new_deadline, result, error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (now(), action, badge_id, name, *employee, previous, new, result, error))

    def claim_scan(self, event_id):
        with self.db:
            self.db.execute("DELETE FROM scans WHERE consumed < ?", (now() - 86400,))
            return bool(self.db.execute("INSERT OR IGNORE INTO scans VALUES (?, ?)",
                                        (event_id, now())).rowcount)


class Manager:
    def __init__(self, client, store, zone, refresh_seconds):
        self.client = client
        self.store = store
        self.zone = zone
        self.refresh_seconds = refresh_seconds
        self.lock = asyncio.Lock()
        self.refresh_failed = False
        self.refreshing = False
        self.synced_once = False

    @property
    def today(self):
        return datetime.now(self.zone).date().isoformat()

    async def refresh(self):
        # Keep the previous snapshot readable throughout the download.
        synced = now()
        rows = []
        for user in await self.client.users():
            match = badge_name(user)
            if match:
                rows.append((user["id"], match[0], match[1].lower(),
                             int(match[2]), user.get("status"), synced))
        async with self.lock:
            recent = {row["id"]: row for row in self.store.db.execute(
                "SELECT id, kind, number, status, synced FROM directory WHERE synced >= ?", (synced,)
            )}
            for index, (user_id, name, kind, number, _, _) in enumerate(rows):
                newer = recent.get(user_id)
                if newer and newer["kind"] == kind and newer["number"] == number:
                    rows[index] = (user_id, name, kind, number, newer["status"], newer["synced"])
            with self.store.db:
                self.store.db.execute("DELETE FROM directory")
                self.store.db.executemany("INSERT INTO directory VALUES (?, ?, ?, ?, ?, ?)", rows)
        if not self.synced_once or self.refresh_failed:
            LOG.info("UniFi badge directory synchronized: %s badges", len(rows))
        else:
            LOG.debug("UniFi badge directory refreshed: %s badges", len(rows))
        self.synced_once = True
        self.refresh_failed = False

    async def refresh_cached_statuses(self):
        """Recheck known accounts when discovery is slow or unavailable."""
        started = now()
        rows = self.store.db.execute("SELECT id, kind, number FROM directory").fetchall()
        limit = asyncio.Semaphore(3)
        results = []

        async def read(row):
            async with limit:
                try:
                    user = await self.client.user(row["id"])
                except ControllerError:
                    return
            match = badge_name(user)
            if match and match[1].lower() == row["kind"] and int(match[2]) == row["number"]:
                results.append((user.get("status"), now(), row["id"]))

        with suppress(TimeoutError):
            async with asyncio.timeout(10):
                await asyncio.gather(*(read(row) for row in rows))
        async with self.lock:
            with self.store.db:
                self.store.db.executemany(
                    "UPDATE directory SET status = ?, synced = ? WHERE id = ? AND synced < ?",
                    ((*result, started) for result in results),
                )

    def list_badges(self, kind):
        rows = self.store.db.execute("""
            SELECT directory.*, leases.deadline, leases.pending,
                   count(*) OVER (PARTITION BY number) AS copies
            FROM directory LEFT JOIN leases USING (id) WHERE kind = ? ORDER BY number
        """, (kind,))
        badges = []
        for row in rows:
            deadline = row["deadline"]
            pending = bool(row["pending"] or (deadline is not None and deadline <= now()))
            stale = now() - row["synced"] > self.refresh_seconds * 2
            status = row["status"] if not stale else None
            last_day = None
            if deadline is not None and not pending:
                last_day = (datetime.fromtimestamp(deadline, self.zone).date()
                            - timedelta(days=1)).isoformat()
            badges.append(dict(id=row["id"], name=row["name"], number=row["number"],
                               status=status, pending=pending, duplicate=row["copies"] > 1,
                               last_day=last_day))
        return badges

    def update_cache(self, user_id, status):
        self.store.db.execute("UPDATE directory SET status = ?, synced = ? WHERE id = ?",
                              (status, now(), user_id))

    async def validated_badge(self, kind, user_id):
        rows = self.list_badges(kind)
        candidate = next((badge for badge in rows if badge["id"] == user_id), None)
        if not candidate or candidate["duplicate"]:
            raise ControllerError("This badge is missing or has a duplicate number.")
        user = await self.client.user(user_id)
        match = badge_name(user)
        if not match or match[1].lower() != kind or int(match[2]) != candidate["number"]:
            raise ControllerError("This user is no longer a matching UniFi badge.")
        return user, match[0]

    async def modify(self, action, kind, user_id, last_day, employee):
        async with self.lock:
            old = self.store.lease(user_id)
            previous = old["deadline"] if old else None
            deadline = None
            name = next((badge["name"] for badge in self.list_badges(kind)
                         if badge["id"] == user_id), user_id)
            LOG.info("Badge %s requested for %s; last valid day=%s", action, name, last_day)
            try:
                user, name = await self.validated_badge(kind, user_id)
                status = user.get("status")
                LOG.debug("Controller status before %s for %s: %s", action, name, status)
                if action == "deactivate":
                    with self.store.db:
                        self.store.put_lease(user_id, name, now(), True)
                        self.store.record(action, user_id, name, employee, previous, None, "pending")
                    await self.client.set_status(user_id, "DEACTIVATED")
                else:
                    deadline = cutoff(last_day, self.zone)
                    if deadline <= now() or (old and (old["pending"] or previous <= now())):
                        raise ControllerError("Choose a current date after pending deactivation clears.")
                    expected = "ACTIVE" if action == "extend" else "DEACTIVATED"
                    if status != expected:
                        raise ControllerError("Badge status changed. Open the badge again.")
                    if action == "activate":
                        with self.store.db:
                            self.store.put_lease(user_id, name, deadline, True)
                            self.store.record(action, user_id, name, employee, previous, deadline, "pending")
                        await self.client.set_status(user_id, "ACTIVE")
                        if deadline <= now():
                            raise ControllerError("The deadline passed during activation.")
                with self.store.db:
                    if action == "deactivate":
                        self.store.db.execute("DELETE FROM leases WHERE id = ?", (user_id,))
                    else:
                        self.store.put_lease(user_id, name, deadline, False)
                    self.update_cache(user_id, "DEACTIVATED" if action == "deactivate" else "ACTIVE")
                    self.store.record(action, user_id, name, employee, previous, deadline, "confirmed")
                LOG.info("Badge %s confirmed for %s; lease saved", action, name)
                return name
            except (ControllerError, ValueError, OverflowError, sqlite3.Error) as err:
                message = str(err) if isinstance(err, ControllerError) else "Badge operation could not be saved."
                LOG.warning("Badge %s failed for %s: %s (%s)", action, name, message, type(err).__name__)
                with self.store.db:
                    self.store.record(action, user_id, name, employee, previous, deadline, "failed", message)
                raise ControllerError(message) from err

    async def expire(self):
        async with self.lock:
            due = self.store.db.execute("SELECT * FROM leases WHERE pending OR deadline <= ?",
                                        (now(),)).fetchall()
            for lease in due:
                user_id, name, deadline, pending = lease
                action = "retry_revocation" if pending else "expire"
                with self.store.db:
                    self.store.put_lease(user_id, name, deadline, True)
                try:
                    user = await self.client.user(user_id)
                    # A renamed or repurposed user requires operator intervention.
                    expected = NAME.fullmatch(name)
                    actual = badge_name(user)
                    if (not expected or not actual or expected[1].lower() != actual[1].lower()
                            or int(expected[2]) != int(actual[2])):
                        raise ControllerError("The managed UniFi user no longer matches the lease.")
                    if user.get("status") != "DEACTIVATED":
                        await self.client.set_status(user_id, "DEACTIVATED")
                except ControllerError as err:
                    LOG.warning("Revocation unresolved for %s: %s", name, err)
                    with self.store.db:
                        self.store.record(action, user_id, name, (None, None), deadline, None,
                                          "pending", str(err))
                    continue
                with self.store.db:
                    self.store.db.execute("DELETE FROM leases WHERE id = ?", (user_id,))
                    self.update_cache(user_id, "DEACTIVATED")
                    self.store.record(action, user_id, name, (None, None), deadline, None, "confirmed")
                LOG.info("Badge %s confirmed for %s", action, name)

    async def verify(self, kind, user_id):
        async with self.lock:
            user, _ = await self.validated_badge(kind, user_id)
            lease = self.store.lease(user_id)
            if (user.get("status") != "ACTIVE" or not lease or lease["pending"]
                    or lease["deadline"] <= now()):
                raise ControllerError("This badge is no longer active.")

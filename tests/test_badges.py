"""Exercise the standalone manager and its reader boundary with fake responses."""

import asyncio
from datetime import date, datetime, timedelta
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "temporary_unifi_badges"))

from aiohttp.test_utils import TestClient, TestServer
from badges import ControllerError, Manager, Store, cutoff
from migration import import_leases, write_leases
from server import Kiosk, PAIRING_PIN, kiosk_app, pairing_cookie
from unifi import Scan, UniFi, parse_scan

ZONE = ZoneInfo("America/Chicago")
EMPLOYEE = ("employee", "Example Employee")


def account(uid, first, last, status="DEACTIVATED"):
    return {"id": uid, "first_name": first, "last_name": last, "status": status}


def hit(user_id="visitor1", reader="reader", door="door", result="ACCESS"):
    return {"_id": "event-id", "_source": {
        "actor": {"id": user_id, "type": "user"},
        "event": {"type": "access.door.unlock", "result": result,
                  "published": int(time() * 1000)},
        "authentication": {"credential_provider": "NFC"},
        "target": [{"id": reader, "type": "UA-ULTRA"}, {"id": door, "type": "door"}],
    }}


class Controller:
    def __init__(self):
        self.accounts = {
            "visitor1": account("visitor1", "Visitor", "001"),
            "contractor1": account("contractor1", "Contractor", "001"),
            "employee": account("employee", "Example", "Employee", "ACTIVE"),
            "other": account("other", "Other", "Employee", "ACTIVE"),
        }
        self.fail = False
        self.events = []

    async def users(self):
        if self.fail:
            raise ControllerError("offline")
        return list(self.accounts.values())

    async def user(self, uid):
        if self.fail:
            raise ControllerError("offline")
        return self.accounts[uid]

    async def set_status(self, uid, status):
        self.accounts[uid]["status"] = status

    async def scans(self, *_args):
        events, self.events = self.events, []
        return events


class BadgeTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "badges.db"
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.client = Controller()
        self.manager = Manager(self.client, self.store, ZONE, 60)
        self.kiosk = Kiosk(self.manager, {"manage_badges": True, "verified_reader": True,
                                        "reader_id": "reader", "door_id": "door"})
        await self.manager.refresh()

    def cutoff_day(self, offset=0):
        return (datetime.now(ZONE).date() + timedelta(days=offset)).isoformat()

    async def test_persisted_cache_status_and_duplicates(self):
        warm = Store(self.path)
        self.addCleanup(warm.db.close)
        manager = Manager(self.client, warm, ZONE, 60)
        self.assertEqual(manager.list_badges("visitor")[0]["status"], "DEACTIVATED")
        self.assertEqual(manager.list_badges("contractor")[0]["number"], 1)
        self.client.accounts["visitor2"] = account("visitor2", "Visitor", "#1")
        await self.manager.refresh()
        with self.assertRaisesRegex(ControllerError, "duplicate"):
            await self.manager.modify("activate", "visitor", "visitor1", self.cutoff_day(), EMPLOYEE)
        self.client.fail = True
        with self.assertRaises(ControllerError):
            await self.manager.refresh()
        self.assertIsNone(manager.list_badges("visitor")[0]["last_day"])
        self.assertEqual(self.manager.list_badges("visitor")[0]["status"], "DEACTIVATED")
        self.assertEqual(len(manager.list_badges("visitor")), 2)

    async def test_cached_badges_keep_individually_confirmed_statuses(self):
        with self.store.db:
            self.store.db.execute("UPDATE directory SET synced = 0")
        self.client.accounts["contractor1"]["status"] = "ACTIVE"
        original = self.client.user

        async def read_one(uid):
            if uid == "visitor1":
                raise ControllerError("Only this reader request failed.")
            return await original(uid)

        self.client.user = read_one
        await self.manager.refresh_cached_statuses()
        self.assertEqual(self.manager.list_badges("contractor")[0]["status"], "ACTIVE")
        self.assertIsNone(self.manager.list_badges("visitor")[0]["status"])
        self.assertEqual(len(self.manager.list_badges("visitor")), 1)
        self.assertIsNone(self.store.lease("contractor1"))

    async def test_refresh_preserves_a_concurrent_activation_without_dropping_other_statuses(self):
        requested = asyncio.Event()
        deliver = asyncio.Event()

        async def delayed():
            requested.set()
            await deliver.wait()
            return [account("contractor1", "Contractor", "001"),
                    account("visitor1", "Visitor", "001", "ACTIVE")]

        self.client.users = delayed
        refreshing = asyncio.create_task(self.manager.refresh())
        await requested.wait()
        await self.manager.modify("activate", "contractor", "contractor1", self.cutoff_day(), EMPLOYEE)
        deliver.set()
        await refreshing
        self.assertEqual(self.manager.list_badges("contractor")[0]["status"], "ACTIVE")
        self.assertEqual(self.manager.list_badges("visitor")[0]["status"], "ACTIVE")

    async def test_issue_extend_and_revoke(self):
        uid = "visitor1"
        await self.manager.modify("activate", "visitor", uid, self.cutoff_day(), EMPLOYEE)
        self.assertEqual(self.manager.list_badges("visitor")[0]["status"], "ACTIVE")
        self.assertFalse(self.store.lease(uid)["pending"])
        with self.assertRaisesRegex(ControllerError, "changed"):
            await self.manager.modify("activate", "visitor", uid, self.cutoff_day(), EMPLOYEE)
        await self.manager.modify("extend", "visitor", uid, self.cutoff_day(2), EMPLOYEE)
        self.assertEqual(self.manager.list_badges("visitor")[0]["last_day"], self.cutoff_day(2))
        await self.manager.modify("deactivate", "visitor", uid, None, EMPLOYEE)
        self.assertEqual(self.manager.list_badges("visitor")[0]["status"], "DEACTIVATED")
        self.assertIsNone(self.store.lease(uid))

    async def test_restarts_and_revocation_retry(self):
        uid = "visitor1"
        with self.store.db:
            self.store.put_lease(uid, "Visitor 001", time()-1, False)
        self.client.accounts[uid]["status"] = "ACTIVE"
        self.client.fail = True
        await self.manager.expire()
        self.assertTrue(self.store.lease(uid)["pending"])
        with self.store.db:
            self.store.put_lease("contractor1", "Contractor 001", time()+3600, True)
        self.client.accounts["contractor1"]["status"] = "ACTIVE"
        self.client.fail = False
        restarted = Store(self.path)
        self.addCleanup(restarted.db.close)
        manager = Manager(self.client, restarted, ZONE, 60)
        await manager.expire()
        self.assertEqual(self.client.accounts[uid]["status"], "DEACTIVATED")
        self.assertEqual(self.client.accounts["contractor1"]["status"], "DEACTIVATED")
        self.assertIsNone(restarted.lease(uid))
        self.assertIsNone(restarted.lease("contractor1"))

    async def test_failed_activation_is_marked_for_safe_recovery(self):
        uid = "visitor1"
        async def unconfirmed(uid, status):
            self.assertTrue(self.store.lease(uid)["pending"])
            self.client.accounts[uid]["status"] = status
            raise ControllerError("write confirmation lost")

        original = self.client.set_status
        self.client.set_status = unconfirmed
        with self.assertRaisesRegex(ControllerError, "confirmation"):
            await self.manager.modify("activate", "visitor", uid, self.cutoff_day(), EMPLOYEE)
        self.client.set_status = original
        await self.manager.expire()
        self.assertEqual(self.client.accounts[uid]["status"], "DEACTIVATED")

    async def test_real_scan_boundary_and_verification(self):
        kiosk = self.kiosk
        tx = kiosk.start("activate", "visitor", "visitor1", self.cutoff_day())
        self.assertGreaterEqual(tx["prompt_delay_ms"], 0)
        self.assertLessEqual(tx["prompt_delay_ms"], 1000)
        tx["started"] -= 0.1
        future = time()
        self.client.events = [
            Scan("stale", "employee", tx["started"]-1, True),
            Scan("employee-scan", "other", future, True),
        ]
        await kiosk.run_task
        self.assertEqual(tx["state"], "success")
        self.assertEqual(self.store.db.execute(
            "SELECT employee_id FROM history WHERE result='confirmed'").fetchone()[0], "other")
        self.assertFalse(self.store.claim_scan("employee-scan"))

        with self.assertRaisesRegex(ControllerError, "recent activation"):
            kiosk.start("verify", "visitor", "visitor1", None)
        wrong = kiosk.start("verify", "visitor", "visitor1", None, tx["token"])
        wrong["started"] -= 0.1
        self.client.events = [Scan("different", "contractor1", time(), True)]
        await kiosk.run_task
        self.assertEqual(wrong["state"], "failed")
        right = kiosk.start("verify", "visitor", "visitor1", None, tx["token"])
        right["started"] -= 0.1
        self.client.events = [Scan("visitor-scan", "visitor1", time(), True)]
        await kiosk.run_task
        self.assertEqual(right["state"], "success")

    async def test_denied_employee_scan_and_temporary_badge_stop_authorization(self):
        self.client.accounts["contractor1"]["status"] = "ACTIVE"
        for scan in [Scan("blocked", "", time(), False),
                     Scan("temporary", "contractor1", time(), True)]:
            tx = self.kiosk.start("activate", "visitor", "visitor1", self.cutoff_day())
            tx["started"] = scan.timestamp - 0.1
            self.client.events = [scan]
            await self.kiosk.run_task
            self.assertEqual(tx["state"], "denied")
            self.assertFalse(self.store.claim_scan(scan.id))
            self.assertIsNone(self.store.lease("visitor1"))
            self.assertEqual(self.client.accounts["visitor1"]["status"], "DEACTIVATED")

    async def test_inactive_and_expired_badges_do_not_verify(self):
        with self.assertRaises(ControllerError):
            await self.manager.verify("visitor", "visitor1")
        self.client.accounts["visitor1"]["status"] = "ACTIVE"
        with self.store.db:
            self.store.put_lease("visitor1", "Visitor 001", time()-1, False)
        with self.assertRaises(ControllerError):
            await self.manager.verify("visitor", "visitor1")

    async def test_store_import_and_rollback_export(self):
        data = {"visitor1": {"name": "Visitor 001", "deadline": 1850000000.123, "pending": True}}
        raw = json.dumps({"version": 1, "key": "temporary_unifi_badges", "data": data}).encode()
        self.assertEqual(import_leases(self.store, raw), 1)
        self.assertEqual(import_leases(self.store, raw), 0)
        output = Path(self.temp.name) / "rollback.json"
        write_leases(self.store, output)
        self.assertEqual(json.loads(output.read_text())["data"], data)

    def test_pairing_pin_and_persistent_secret(self):
        self.assertIsNotNone(PAIRING_PIN.fullmatch("0123"))
        for invalid in ("", "123", "12345", "abcd", "1234\n", "１２３４"):
            self.assertIsNone(PAIRING_PIN.fullmatch(invalid))
        secret_path = Path(self.temp.name) / "pairing-secret"
        cookie = pairing_cookie("0123", secret_path)
        self.assertEqual(len(cookie), 64)
        self.assertEqual(cookie, pairing_cookie("0123", secret_path))
        self.assertNotEqual(cookie, pairing_cookie("1234", secret_path))
        self.assertNotEqual(cookie, pairing_cookie("0123", Path(self.temp.name) / "other-secret"))

    async def test_pairing_cookie_and_origin(self):
        app = kiosk_app(Kiosk(self.manager, {
            "tablet_ip": "127.0.0.1", "kiosk_pin": "0123",
            "inactivity_seconds": 120, "manage_badges": False,
        }), pairing_secret_path=Path(self.temp.name) / "pairing-secret")
        async with TestClient(TestServer(app)) as client:
            denied = await client.get("/api/settings")
            self.assertEqual(denied.status, 401)
            no_origin = await client.post("/api/pair", json={"pin": "0123"})
            self.assertEqual(no_origin.status, 403)
            response = await client.post("/api/pair", json={"pin": "0123"},
                                         headers={"Origin": f"https://127.0.0.1:{client.server.port}"})
            self.assertTrue(response.cookies["kiosk"]["httponly"])
            self.assertTrue(response.cookies["kiosk"]["secure"])
            settings = await client.get("/api/settings", cookies={"kiosk": response.cookies["kiosk"].value})
            self.assertEqual(settings.status, 200)

    async def test_pairing_rate_limit(self):
        app = kiosk_app(Kiosk(self.manager, {
            "tablet_ip": "127.0.0.1", "kiosk_pin": "0123",
            "inactivity_seconds": 120, "manage_badges": False,
        }), pairing_secret_path=Path(self.temp.name) / "pairing-secret")
        async with TestClient(TestServer(app)) as client:
            headers = {"Origin": f"https://127.0.0.1:{client.server.port}"}
            with patch("server.time", return_value=1000) as clock:
                for _ in range(5):
                    wrong = await client.post("/api/pair", json={"pin": "9999"}, headers=headers)
                    self.assertEqual(wrong.status, 401)
                    clock.return_value += 3
                blocked = await client.post("/api/pair", json={"pin": "0123"}, headers=headers)
                self.assertEqual(blocked.status, 429)
                clock.return_value += 300
                paired = await client.post("/api/pair", json={"pin": "0123"}, headers=headers)
                self.assertEqual(paired.status, 200)

    async def test_ingress_requires_supervisor_login_and_scopes_pilot(self):
        kiosk = self.kiosk
        kiosk.settings.update(tablet_ip="", kiosk_pin="", inactivity_seconds=120,
                              ingress_test_badge="Visitor 001")
        headers = {"X-Remote-User-Id": "ha-user", "Sec-Fetch-Site": "same-origin"}
        async with TestClient(TestServer(kiosk_app(kiosk, ingress=True))) as client:
            wrong_proxy = await client.get("/api/settings", headers=headers)
            self.assertEqual(wrong_proxy.status, 403)
            with patch("server.SUPERVISOR_IP", "127.0.0.1"):
                no_user = await client.get("/api/settings")
                self.assertEqual(no_user.status, 403)
                settings = await client.get("/api/settings", headers=headers)
                self.assertEqual(settings.status, 200)
                self.assertIn("frame-ancestors 'self'", settings.headers["Content-Security-Policy"])
                body = {"action": "activate", "kind": "contractor", "id": "contractor1",
                        "last_day": self.cutoff_day()}
                cross_site = await client.post("/api/transaction", json=body,
                                               headers=headers | {"Sec-Fetch-Site": "cross-site"})
                self.assertEqual(cross_site.status, 403)
                out_of_scope = await client.post("/api/transaction",
                                                 json=body | {"action": "reader_check"}, headers=headers)
                self.assertEqual(out_of_scope.status, 409)
                started = await client.post("/api/transaction", json=body, headers=headers)
                self.assertEqual(started.status, 200)
                path = "/api/transaction/" + (await started.json())["token"]
                another = await client.get(path, headers=headers | {"X-Remote-User-Id": "other"})
                self.assertEqual(another.status, 409)
                returned = await client.post(path + "/cancel", json={}, headers=headers)
                self.assertEqual(returned.status, 200)

    async def test_reader_check_can_confirm_employee_without_issuing_badge(self):
        kiosk = self.kiosk
        kiosk.settings.update(tablet_ip="", kiosk_pin="", inactivity_seconds=120,
                              ingress_test_badge="Contractor 001", manage_badges=False,
                              verified_reader=False)
        headers = {"X-Remote-User-Id": "ha-user", "Sec-Fetch-Site": "same-origin"}
        payload = {"action": "reader_check", "kind": "contractor", "id": "contractor1"}
        with self.assertRaisesRegex(ControllerError, "paused"):
            kiosk.start("activate", "contractor", "contractor1", self.cutoff_day())
        async with TestClient(TestServer(kiosk_app(kiosk, ingress=True))) as client:
            with patch("server.SUPERVISOR_IP", "127.0.0.1"):
                # Populate the fake controller after the transaction has an exact start time.
                async def scans(since, reader_id, door_id):
                    self.assertEqual((reader_id, door_id), ("reader", "door"))
                    return [Scan("test", "employee", time(), True)]
                self.client.scans = scans
                response = await client.post("/api/transaction", json=payload, headers=headers)
                self.assertEqual(response.status, 200)
                kiosk.current["started"] -= 0.1
                await kiosk.run_task
                self.assertEqual(kiosk.current["state"], "success")
        self.assertIsNone(self.store.lease("contractor1"))
        self.assertEqual(self.client.accounts["contractor1"]["status"], "DEACTIVATED")

    async def test_admin_bypass_can_activate_and_deactivate_a_regular_badge(self):
        kiosk = self.kiosk
        kiosk.settings.update(tablet_ip="", kiosk_pin="", inactivity_seconds=120,
                              ingress_test_badge="Visitor 001", ingress_test_user="pilot-admin",
                              ingress_test_bypass=False)
        headers = {"X-Remote-User-Id": "pilot-admin", "Sec-Fetch-Site": "same-origin"}
        body = {"action": "activate", "kind": "contractor", "id": "contractor1",
                "last_day": self.cutoff_day()}
        async with TestClient(TestServer(kiosk_app(kiosk, ingress=True))) as client:
            with patch("server.SUPERVISOR_IP", "127.0.0.1"):
                response = await client.post("/api/transaction", json=body, headers=headers)
                path = "/api/transaction/" + (await response.json())["token"] + "/test-bypass"
                disabled = await client.post(path, json={}, headers=headers)
                self.assertEqual(disabled.status, 409)
                kiosk.settings["ingress_test_bypass"] = True
                denied = await client.post(path, json={},
                                           headers=headers | {"X-Remote-User-Id": "other"})
                self.assertEqual(denied.status, 409)
                self.assertIsNone(self.store.lease("contractor1"))
                accepted = await client.post(path, json={}, headers=headers)
                self.assertEqual(accepted.status, 200)
                duplicate = await client.post(path, json={}, headers=headers)
                self.assertEqual(duplicate.status, 409)
                await asyncio.wait_for(kiosk.run_task, 3)
                self.assertEqual(self.client.accounts["contractor1"]["status"], "ACTIVE")
                lease = self.store.lease("contractor1")
                self.assertFalse(lease["pending"])
                self.assertEqual(lease["deadline"], cutoff(self.cutoff_day(), ZONE))
                response = await client.post("/api/transaction",
                                             json=body | {"action": "deactivate"}, headers=headers)
                path = "/api/transaction/" + (await response.json())["token"] + "/test-bypass"
                accepted = await client.post(path, json={}, headers=headers)
                self.assertEqual(accepted.status, 200)
                await asyncio.wait_for(kiosk.run_task, 3)
        self.assertEqual(self.client.accounts["contractor1"]["status"], "DEACTIVATED")
        self.assertIsNone(self.store.lease("contractor1"))
        entries = self.store.db.execute(
            "SELECT action, employee_id FROM history WHERE result='confirmed' ORDER BY id")
        self.assertEqual([tuple(row) for row in entries],
                         [("activate", "ha:pilot-admin"), ("deactivate", "ha:pilot-admin")])

    async def test_unifi_rejects_partial_pages(self):
        client = UniFi(None, {"controller_url": "https://test", "api_token": "test", "verify_ssl": True})
        first = {"data": [account("visitor1", "Visitor", "1")], "pagination": {"page_num": 1, "total": 2}}
        second = {"data": [], "pagination": {"page_num": 2, "total": 2}}
        replies = iter((first, second))
        async def request(*_args, **_kwargs):
            return next(replies)
        client.request = request
        with self.assertRaisesRegex(ControllerError, "incomplete"):
            await client.users()

    async def test_access_log_mapping(self):
        self.assertEqual(parse_scan(hit(), "reader", "door").user_id, "visitor1")
        self.assertFalse(parse_scan(hit(result="BLOCKED"), "reader", "door").granted)
        self.assertIsNone(parse_scan(hit(reader="different"), "reader", "door"))
        self.assertIsNone(parse_scan(hit(door="different"), "reader", "door"))
        self.assertIsNone(parse_scan(hit() | {"_id": ""}, "reader", "door"))

    async def test_midnight_cutoff_through_dst(self):
        self.assertEqual(cutoff("2026-03-08", ZONE) - cutoff("2026-03-07", ZONE), 23*3600)
        self.assertEqual(cutoff("2026-11-01", ZONE) - cutoff("2026-10-31", ZONE), 25*3600)
        self.assertEqual(datetime.fromtimestamp(cutoff("2026-03-08", ZONE), ZONE).date(),
                         date(2026, 3, 9))

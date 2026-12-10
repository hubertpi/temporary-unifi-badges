"""Local HTTPS kiosk and background badge management."""

import asyncio
from contextlib import suppress
import hashlib
import hmac
import ipaddress
import json
import logging
from math import ceil
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import ssl
from time import monotonic, time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

from badges import ControllerError, Manager, Store, badge_name, cutoff
from migration import import_leases, write_leases
from unifi import UniFi

LOG = logging.getLogger(__name__)
ASSETS = Path(__file__).with_name("web")
ACTIONS = {"activate", "extend", "deactivate", "verify"}
KINDS = {"visitor", "contractor"}
ID = re.compile(r"[-A-Za-z0-9_]{1,128}")
WAIT_SECONDS = 25
SCAN_POLL_SECONDS = 0.4
PAIRING_PIN = re.compile(r"[0-9]{4}")
SUPERVISOR_IP = "172.30.32.2"
LOCAL_NETWORKS = tuple(ipaddress.IPv4Network(net) for net in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
))


class Kiosk:
    def __init__(self, manager, settings):
        self.manager = manager
        self.settings = settings
        self.current = None
        self.run_task = None
        self.activation = None
        self.sync_tasks = set()

    @property
    def can_manage(self):
        return self.settings["manage_badges"] and self.settings["verified_reader"]

    @property
    def can_check_reader(self):
        return bool(self.settings["reader_id"] and self.settings["door_id"])

    def can_show_bypass(self, owner):
        user_id = self.settings.get("ingress_test_user")
        return (self.can_manage and bool(self.settings.get("ingress_test_bypass"))
                and bool(user_id) and owner == ("ingress", user_id))

    def can_bypass(self, tx):
        return (self.can_show_bypass(tx["owner"]) and tx["action"] in {"activate", "deactivate"}
                and tx["state"] == "waiting"
                and time() - tx["started"] < WAIT_SECONDS)

    def record(self, transaction, result, error=None):
        m = self.manager
        with m.store.db:
            lease = m.store.lease(transaction["badge_id"])
            m.store.record(transaction["action"], transaction["badge_id"], transaction["name"],
                           (None, None), lease["deadline"] if lease else None, None, result, error)

    def start(self, action, kind, user_id, last_day, activation_token=None, owner=None):
        m = self.manager
        if action == "reader_check":
            if not owner or owner[0] != "ingress" or not self.can_check_reader:
                raise ControllerError("Configure the UniFi reader and its logical door first.")
        elif not self.can_manage:
            raise ControllerError("Badge issuance is paused until the pilot cutover.")
        if self.run_task and not self.run_task.done():
            raise ControllerError("Finish the current scan first.")
        badge = next((row for row in m.list_badges(kind) if row["id"] == user_id), None)
        if not badge or badge["duplicate"] or badge["pending"]:
            raise ControllerError("This badge is unavailable.")
        if action == "verify":
            activation = self.activation
            if (not activation or activation["token"] != activation_token
                    or activation["badge_id"] != user_id or activation["kind"] != kind or activation["owner"] != owner
                    or time() - activation["finished"] > 300):
                raise ControllerError("Open Test from a recent activation.")
        else:
            self.activation = None
        if action in {"activate", "extend"}:
            try:
                if cutoff(last_day, m.zone) <= time():
                    raise ValueError
            except (ValueError, TypeError, OverflowError):
                raise ControllerError("Choose today or a future date.") from None
        started = time()
        transaction = {
            "token": secrets.token_urlsafe(24), "action": action, "kind": kind,
            "badge_id": user_id, "name": badge["name"], "last_day": last_day, "owner": owner,
            "state": "waiting", "started": started, "prompt_delay_ms": ceil((ceil(started) - started) * 1000),
            "changed": asyncio.Event(),
        }
        LOG.info("Kiosk %s started for %s via %s; last day=%s; reader=%s door=%s",
                 action, badge["name"], owner[0] if owner else "unknown", last_day,
                 self.settings["reader_id"], self.settings["door_id"])
        self.current = transaction
        self.run_task = asyncio.create_task(self.run(transaction))
        return transaction

    @staticmethod
    def state(transaction, state, message=None):
        if state in {"success", "denied", "failed"}:
            LOG.log(logging.INFO if state == "success" else logging.WARNING,
                    "Kiosk %s %s for %s (%.2fs)%s", transaction["action"], state,
                    transaction["name"], time() - transaction["started"],
                    ": " + message if message else "")
        else:
            LOG.debug("Kiosk %s for %s: %s -> %s", transaction["action"],
                      transaction["name"], transaction["state"], state)
        transaction.update(state=state, message=message)
        transaction["changed"].set()
        transaction["changed"] = asyncio.Event()

    def succeed(self, tx):
        if tx["action"] == "activate":
            tx["finished"] = time()
            self.activation = tx
        self.state(tx, "success")
        if tx["action"] == "activate" and self.settings.get("sync_experiment", False):
            task = asyncio.create_task(self.try_sync(tx["name"]))
            self.sync_tasks.add(task)
            task.add_done_callback(self.sync_tasks.discard)

    async def try_sync(self, name):
        try:
            async with asyncio.timeout(20):
                accepted, attempted, skipped = await self.manager.client.hub_refresh.refresh()
            LOG.info("Hub refresh experiment for %s: %d/%d alias writes accepted; %d offline/rebooting skipped; synchronization unconfirmed",
                     name, accepted, attempted, skipped)
        except ControllerError as err:
            LOG.warning("Hub refresh experiment for %s: %s; activation unchanged", name, err)
        except Exception as err:
            LOG.warning("Hub refresh experiment for %s failed (%s); activation unchanged",
                        name, type(err).__name__)

    def deny(self, tx, message):
        self.record(tx, "denied", message)
        self.state(tx, "denied", message)

    async def run(self, tx):
        m = self.manager
        action = tx["action"]
        verify = action == "verify"
        message = "No scan received. Try again."
        reader_error = False
        try:
            while tx.get("test_bypass") or time() - tx["started"] < WAIT_SECONDS:
                if tx.get("test_bypass"):
                    LOG.info("Authorized Ingress test bypass for %s %s", action, tx["name"])
                    tx["employee_validated"] = True
                    tx["name"] = await m.modify(
                        action, tx["kind"], tx["badge_id"], tx["last_day"],
                        ("ha:" + tx["owner"][1], "Home Assistant test bypass"),
                    )
                    self.succeed(tx)
                    return
                try:
                    scans = await m.client.scans(
                        tx["started"], self.settings["reader_id"], self.settings["door_id"])
                    if reader_error:
                        LOG.info("Reader event polling recovered")
                        reader_error = False
                    message = "No scan received. Try again."
                    LOG.debug("Reader poll for %s: %d matching NFC event(s)", tx["name"], len(scans))
                except (ControllerError, KeyError, TypeError) as err:
                    detail = str(err) if isinstance(err, ControllerError) else type(err).__name__
                    LOG.log(logging.DEBUG if reader_error else logging.WARNING,
                            "Reader event polling failed for %s: %s", tx["name"], detail)
                    reader_error = True
                    message = "Reader events unavailable. Try again."
                    scans = ()
                if tx.get("test_bypass"):
                    continue
                for scan in scans:
                    if time() - tx["started"] >= WAIT_SECONDS:
                        break
                    if not tx["started"] < scan.timestamp <= min(time(), tx["started"] + WAIT_SECONDS):
                        continue
                    if not m.store.claim_scan(scan.id):
                        continue
                    LOG.info("Fresh NFC scan for %s %s: %s%s", action, tx["name"],
                             "granted" if scan.granted else "denied",
                             ("; selected badge matches" if scan.user_id == tx["badge_id"]
                              else "; selected badge does not match") if verify else "")
                    tx["scan_received"] = True
                    self.state(tx, "processing")
                    if verify:
                        if not scan.granted or scan.user_id != tx["badge_id"]:
                            raise ControllerError("Badge could not be verified.")
                        await m.verify(tx["kind"], tx["badge_id"])
                        self.record(tx, "verified")
                    else:
                        if not scan.granted:
                            self.deny(tx, "UniFi denied access at this reader.")
                            return
                        try:
                            employee = await m.client.user(scan.user_id)
                        except ControllerError:
                            if tx.get("test_bypass"):
                                break
                            raise
                        if tx.get("test_bypass"):
                            break
                        if time() - tx["started"] >= WAIT_SECONDS:
                            raise ControllerError("Authorization timed out. Try again.")
                        if badge_name(employee) or employee.get("status") != "ACTIVE":
                            self.deny(tx, "This badge cannot authorize badge changes.")
                            return
                        LOG.info("Employee NFC authorization accepted for %s %s", action, tx["name"])
                        employee_name = " ".join(employee.get(key) or "" for key in ("first_name", "last_name")).strip()
                        if action == "reader_check":
                            with m.store.db:
                                m.store.record(action, tx["badge_id"], tx["name"],
                                               (scan.user_id, employee_name), None, None, "verified")
                            tx["name"] = "Employee badge recognized"
                        else:
                            tx["employee_validated"] = True
                            tx["name"] = await m.modify(action, tx["kind"], tx["badge_id"],
                                                        tx["last_day"], (scan.user_id, employee_name))
                    self.succeed(tx)
                    return
                await asyncio.sleep(SCAN_POLL_SECONDS if not reader_error else 1)
            self.record(tx, "timeout", message)
            self.state(tx, "failed", message)
        except asyncio.CancelledError:
            if tx["state"] == "waiting":
                self.record(tx, "cancelled")
                self.state(tx, "failed", "Scan cancelled.")
            raise
        except ControllerError as err:
            if verify or tx["state"] == "waiting" or not tx.get("employee_validated"):
                self.record(tx, "failed", str(err))
            self.state(tx, "failed", str(err))
        except Exception:
            LOG.exception("Unexpected kiosk operation failure (%s for %s)", action, tx["name"])
            self.state(tx, "failed", "Operation could not be confirmed.")


def public_transaction(tx):
    return {key: tx.get(key) for key in ("token", "state", "message", "name", "prompt_delay_ms", "scan_received")}


def pairing_cookie(pin, secret_path=Path("/data/kiosk-pairing-secret")):
    """Keep the cookie unguessable with a short PIN and rotate it when the PIN changes."""
    try:
        secret = secret_path.read_bytes()
    except FileNotFoundError:
        secret = secrets.token_bytes(32)
        try:
            with os.fdopen(os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as key:
                key.write(secret)
        except FileExistsError:
            secret = secret_path.read_bytes()
    if len(secret) != 32:
        raise ValueError("Invalid stored kiosk pairing secret.")
    return hmac.new(secret, b"temporary-unifi-badges kiosk:" + pin.encode(), hashlib.sha256).hexdigest()


def kiosk_app(kiosk, *, ingress=False, pairing_secret_path=Path("/data/kiosk-pairing-secret")):
    settings = kiosk.settings
    m = kiosk.manager
    device = None
    if not ingress and settings["tablet_ip"]:
        device = ipaddress.IPv4Address(settings["tablet_ip"])
    pin = settings["kiosk_pin"]
    cookie = None if ingress else pairing_cookie(pin, pairing_secret_path)
    pairing_failure_until = 0.0
    pairing_failures = 0
    ingress_secret = secrets.token_bytes(32) if ingress else None

    def csrf_for(principal):
        return hmac.new(ingress_secret, principal.encode(), hashlib.sha256).hexdigest()

    @web.middleware
    async def diagnostics(request, handler):
        started = monotonic()
        # Route templates omit transaction tokens. Never log raw URLs.
        resource = request.match_info.route.resource
        route = resource.canonical if resource else "<unmatched>"
        api = request.path.startswith("/api/")
        try:
            response = await handler(request)
        except web.HTTPException as err:
            if not api:
                raise
            response = web.json_response({"message": f"Kiosk request failed (HTTP {err.status})."},
                                         status=err.status)
        except Exception:
            LOG.exception("Unexpected kiosk HTTP error: %s %s", request.method, route)
            if not api:
                raise
            response = web.json_response({"message": "Kiosk server error. Check the add-on log."}, status=500)
        if api:
            LOG.log(logging.WARNING if response.status >= 400 else logging.DEBUG,
                    "Kiosk %s %s %s -> HTTP %d (%.0f ms)",
                    "Ingress" if ingress else "HTTPS", request.method, route,
                    response.status, (monotonic() - started) * 1000)
            if response.status >= 400 and response.content_type != "application/json":
                response = web.json_response(
                    {"message": f"Kiosk request rejected (HTTP {response.status}). Reload the kiosk and try again."},
                    status=response.status)
                response.headers["Cache-Control"] = "no-store"
        return response

    @web.middleware
    async def protect(request, handler):
        if ingress:
            principal = request.headers.get("X-Remote-User-Id")
            if request.remote != SUPERVISOR_IP or not principal:
                LOG.warning("Ingress rejected: supervisor source or authenticated user missing")
                return web.Response(status=403)
            request["owner"] = ("ingress", principal)
            # A per-user, per-process token from the authenticated settings response
            # works even when the browser or Ingress omits Fetch Metadata headers.
            supplied = request.headers.get("X-Kiosk-CSRF", "")
            same_origin = hmac.compare_digest(supplied.encode(), csrf_for(principal).encode())
        else:
            try:
                peer = ipaddress.IPv4Address(request.remote)
            except (ValueError, TypeError):
                return web.Response(status=403)
            if not any(peer in subnet for subnet in LOCAL_NETWORKS) or (device and peer != device):
                return web.Response(status=403)
            request["owner"] = ("kiosk", str(peer))
            same_origin = request.headers.get("Origin") == f"https://{request.host}"
        if request.method == "POST" and (not same_origin
                                        or request.content_type != "application/json"):
            LOG.warning("Kiosk POST rejected: %s=%s json_content=%s",
                        "csrf_valid" if ingress else "same_origin", same_origin,
                        request.content_type == "application/json")
            return web.Response(status=403)
        if not ingress and request.path.startswith("/api/") and request.path != "/api/pair":
            if not hmac.compare_digest(request.cookies.get("kiosk", "").encode(), cookie.encode()):
                return web.json_response({"message": "Pair this tablet with the kiosk."}, status=401)
        try:
            response = await handler(request)
        except ControllerError as err:
            LOG.warning("Kiosk request refused: %s", err)
            response = web.json_response({"message": str(err)}, status=409)
        except (ValueError, TypeError, KeyError) as err:
            LOG.warning("Invalid kiosk request (%s)", type(err).__name__)
            response = web.json_response({"message": "Invalid kiosk request."}, status=400)
        ancestors = "'self'" if ingress else "'none'"
        response.headers.update({
            "Cache-Control": "no-store",
            "Content-Security-Policy": f"default-src 'self'; frame-ancestors {ancestors}; base-uri 'none'; form-action 'self'",
            "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        })
        return response

    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(_request):
        return web.FileResponse(ASSETS / "index.html")

    @routes.get("/assets/{name}")
    async def asset(request):
        name = request.match_info["name"]
        if name not in {"kiosk.js", "kiosk.css", "airframe-blueprint.png", "technetics-logo-original.png"}:
            raise web.HTTPNotFound()
        return web.FileResponse(ASSETS / name)

    @routes.post("/api/pair")
    async def pair(request):
        nonlocal pairing_failure_until, pairing_failures
        if ingress:
            raise web.HTTPNotFound()
        if time() < pairing_failure_until:
            return web.json_response({"message": "Wait a moment and try again."}, status=429)
        supplied = (await request.json())["pin"]
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode(), pin.encode()):
            pairing_failures += 1
            if pairing_failures >= 5:
                pairing_failure_until = time() + 300
                pairing_failures = 0
            else:
                pairing_failure_until = time() + 3
            return web.json_response({"message": "Pairing code did not match."}, status=401)
        pairing_failures = 0
        response = web.json_response({})
        response.set_cookie("kiosk", cookie, secure=True, httponly=True, samesite="Strict",
                            max_age=365 * 86400)
        return response

    @routes.get("/api/settings")
    async def options(request):
        pilot_badge = settings.get("ingress_test_badge", "") if ingress else ""
        return web.json_response({
            "inactivity": settings["inactivity_seconds"],
            "csrf": csrf_for(request["owner"][1]) if ingress else None,
            "can_manage": kiosk.can_manage,
            "pilot_badge": pilot_badge,
            "reader_check": ingress and kiosk.can_check_reader,
            "test_bypass": kiosk.can_show_bypass(request["owner"]),
        })

    @routes.get("/api/badges/{kind}")
    async def directory(request):
        kind = request.match_info["kind"]
        if kind not in KINDS:
            raise ValueError
        return web.json_response({"badges": m.list_badges(kind), "today": m.today,
                                  "refreshing": m.refreshing})

    @routes.post("/api/transaction")
    async def start(request):
        data = await request.json()
        action, kind, user_id = (data[key] for key in ("action", "kind", "id"))
        allowed_actions = ACTIONS | {"reader_check"} if ingress else ACTIONS
        if action not in allowed_actions or kind not in KINDS or not ID.fullmatch(user_id):
            raise ValueError
        if action == "reader_check":
            allowed_badge = settings.get("ingress_test_badge", "")
            badge = next((badge for badge in m.list_badges(kind) if badge["id"] == user_id), None)
            if not allowed_badge or not badge or badge["name"] != allowed_badge:
                raise ControllerError("Use the configured pilot badge for a reader check.")
        tx = kiosk.start(action, kind, user_id, data.get("last_day"),
                         data.get("activation_token"), request["owner"])
        return web.json_response(public_transaction(tx))

    def lookup(request):
        tx = kiosk.current
        if not tx or tx["token"] != request.match_info["token"] or tx["owner"] != request["owner"]:
            raise ControllerError("Scan session ended. Start again.")
        return tx

    @routes.get("/api/transaction/{token}")
    async def status(request):
        tx = lookup(request)
        if request.query.get("state") == tx["state"] and tx["state"] in {"waiting", "processing"}:
            with suppress(TimeoutError):
                await asyncio.wait_for(tx["changed"].wait(), 15)
        return web.json_response(public_transaction(tx))

    @routes.post("/api/transaction/{token}/cancel")
    async def cancel(request):
        tx = lookup(request)
        if tx["state"] == "waiting":
            kiosk.run_task.cancel()
            with suppress(asyncio.CancelledError):
                await kiosk.run_task
            kiosk.state(tx, "failed", "Scan cancelled.")
        return web.json_response(public_transaction(tx))

    @routes.post("/api/transaction/{token}/test-bypass")
    async def test_bypass(request):
        tx = lookup(request)
        if not kiosk.can_bypass(tx):
            raise ControllerError("Test bypass is unavailable for this transaction.")
        tx["test_bypass"] = True
        kiosk.state(tx, "processing")
        return web.json_response(public_transaction(tx))

    app = web.Application(middlewares=[diagnostics, protect], client_max_size=4096)
    app.add_routes(routes)
    return app


def configuration():
    settings = json.loads(Path("/data/options.json").read_text())
    url = urlsplit(settings["controller_url"])
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.path not in {"", "/"} or url.query or url.fragment):
        raise ValueError("Configure a local HTTPS UniFi Access origin.")
    if not settings["api_token"]:
        raise ValueError("Set a UniFi Access API token.")
    if settings["verified_reader"] and (
        not ID.fullmatch(settings["reader_id"]) or not ID.fullmatch(settings["door_id"])
        or settings["reader_id"] == settings["door_id"]
    ):
        LOG.error("Reader authorization is paused. Configure distinct device and door IDs.")
        settings["verified_reader"] = False
    return settings


async def background(manager, manage):
    async def refresh():
        async def check_cached_badges():
            try:
                await manager.refresh_cached_statuses()
            except sqlite3.Error:
                LOG.exception("Could not refresh cached badge statuses")

        manager.refreshing = True
        await check_cached_badges()
        while True:
            manager.refreshing = True
            try:
                await manager.refresh()
            except (ControllerError, TimeoutError, KeyError, TypeError, ValueError, sqlite3.Error) as err:
                manager.refresh_failed = True
                detail = str(err) if isinstance(err, ControllerError) else type(err).__name__
                LOG.warning("Badge directory refresh failed (%s). Checking cached badges.", detail)
                await check_cached_badges()
            finally:
                manager.refreshing = False
            await asyncio.sleep(min(manager.refresh_seconds, 10) if manager.refresh_failed
                                else manager.refresh_seconds)

    async def expire():
        while True:
            try:
                await manager.expire()
            except sqlite3.Error:
                LOG.exception("Lease storage error during expiration")
            await asyncio.sleep(15)

    async with asyncio.TaskGroup() as group:
        if manage:
            group.create_task(expire())
        group.create_task(refresh())


async def main():
    settings = configuration()
    level = settings.get("log_level", "info").upper()
    logging.getLogger().setLevel(getattr(logging, level, logging.INFO))
    LOG.info("Temporary UniFi Badges 1.0.19 starting; log level=%s", level)
    LOG.info("Reader=%s door=%s; management=%s verified_reader=%s HTTPS kiosk=%s; timezone=%s",
             settings["reader_id"] or "<unset>", settings["door_id"] or "<unset>",
             settings["manage_badges"], settings["verified_reader"], settings["serve_kiosk"], settings["timezone"])
    LOG.info("Experimental hub refresh enabled=%s", settings.get("sync_experiment", False))
    store = Store("/data/badges.sqlite3")
    legacy = Path("/config/legacy-leases.json")
    if settings["manage_badges"] and legacy.is_file():
        LOG.info("Imported %s legacy leases", import_leases(store, legacy.read_bytes()))
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
        manager = Manager(UniFi(session, settings), store, ZoneInfo(settings["timezone"]),
                          settings["refresh_seconds"])
        kiosk = Kiosk(manager, settings)
        ingress_runner = web.AppRunner(kiosk_app(kiosk, ingress=True), access_log=None)
        await ingress_runner.setup()
        await web.TCPSite(ingress_runner, "0.0.0.0", 8099).start()
        LOG.info("Home Assistant Ingress listening on port 8099")
        runner = None
        if settings["serve_kiosk"]:
            try:
                if not PAIRING_PIN.fullmatch(settings["kiosk_pin"]):
                    raise ValueError("Set a 4-digit tablet pairing PIN.")
                if settings["tablet_ip"]:
                    ipaddress.IPv4Address(settings["tablet_ip"])
                ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
                ssl_context.load_cert_chain(
                    Path("/ssl") / Path(settings["tls_certificate"]).name,
                    Path("/ssl") / Path(settings["tls_key"]).name,
                )
                runner = web.AppRunner(kiosk_app(kiosk), access_log=None)
                await runner.setup()
                await web.TCPSite(runner, "0.0.0.0", 8443, ssl_context=ssl_context).start()
                LOG.info("Direct HTTPS kiosk listening on port 8443")
            except (OSError, ValueError, RuntimeError):
                LOG.exception("HTTPS kiosk unavailable. Badge background tasks will continue.")
                if runner:
                    await runner.cleanup()
                    runner = None
        try:
            await background(manager, settings["manage_badges"])
        finally:
            if kiosk.run_task and not kiosk.run_task.done():
                kiosk.run_task.cancel()
                with suppress(asyncio.CancelledError):
                    await kiosk.run_task
            for task in list(kiosk.sync_tasks):
                task.cancel()
            if kiosk.sync_tasks:
                await asyncio.gather(*list(kiosk.sync_tasks), return_exceptions=True)
            if runner:
                await runner.cleanup()
            await ingress_runner.cleanup()
            try:
                if settings["manage_badges"]:
                    write_leases(store, Path("/config/leases-for-rollback.json"))
            finally:
                store.db.close()


async def serve():
    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    with suppress(asyncio.CancelledError):
        await main()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    asyncio.run(serve())

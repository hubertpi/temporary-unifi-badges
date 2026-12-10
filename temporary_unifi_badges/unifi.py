"""UniFi Access Developer API client."""

import asyncio
import logging
from time import monotonic
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import aiohttp


from badges import ControllerError

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Scan:
    id: str
    user_id: str
    timestamp: float
    granted: bool


def parse_scan(hit, reader_id, door_id):
    """Accept only documented system log fields that identify the configured kiosk."""
    try:
        source = hit["_source"]
        event = source["event"]
        authentication = source["authentication"]
        actor = source["actor"]
        targets = source["target"]
        event_id = hit["_id"]
        published = event["published"]
        if (event["type"] != "access.door.unlock"
                or authentication["credential_provider"] != "NFC"
                or event["result"] not in {"ACCESS", "BLOCKED"}
                or not isinstance(event_id, str) or not event_id
                or type(published) is not int or published < 10**12):
            return None
        if (not any(target["id"] == reader_id and target["type"] != "door"
                    for target in targets)
                or not any(target["id"] == door_id and target["type"] == "door"
                           for target in targets)):
            return None
        granted = event["result"] == "ACCESS"
        if granted and (actor["type"] != "user" or not isinstance(actor["id"], str)
                        or not actor["id"]):
            return None
        return Scan(event_id, actor.get("id", ""), published / 1000, granted)
    except (KeyError, TypeError, AttributeError):
        return None


class UniFi:
    def __init__(self, session, settings):
        self.session = session
        self.base = settings["controller_url"].rstrip("/") + "/api/v1/developer"
        self.headers = {"Authorization": "Bearer " + settings["api_token"]}
        self.verify_ssl = settings["verify_ssl"]
        self.hub_refresh = HubRefresh(settings)

    async def request(self, method, path, **kwargs):
        started = monotonic()
        # Do not log headers, bodies, user IDs or credential material.
        endpoint = ("/users/:id" if path.startswith("/users/") else
                    "/credentials/nfc_cards/tokens/:token" if path.startswith("/credentials/nfc_cards/tokens/") else path)
        try:
            async with self.session.request(
                method, self.base + path, headers=self.headers,
                ssl=self.verify_ssl, allow_redirects=False, **kwargs
            ) as response:
                LOG.debug("UniFi %s %s -> HTTP %d (%.0f ms)", method, endpoint,
                          response.status, (monotonic() - started) * 1000)
                if response.status != 200:
                    raise ControllerError(f"UniFi returned HTTP {response.status}.")
                body = await response.json()
                if body is None:
                    raise ControllerError("UniFi returned an empty JSON response.")
                if not isinstance(body, dict) or body.get("code") != "SUCCESS":
                    raise ControllerError("UniFi rejected the request.")
                return body
        except ControllerError as err:
            LOG.warning("UniFi %s %s failed: %s", method, endpoint, err)
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            LOG.warning("UniFi %s %s failed after %.0f ms: %s", method, endpoint,
                        (monotonic() - started) * 1000, type(err).__name__)
            raise ControllerError("Could not confirm the operation with UniFi.") from err

    async def user(self, user_id):
        body = await self.request("GET", "/users/" + quote(user_id, safe=""))
        user = body.get("data")
        if not isinstance(user, dict) or user.get("id") != user_id:
            raise ControllerError("UniFi returned a different user.")
        return user

    async def set_status(self, user_id, status):
        await self.request("PUT", "/users/" + quote(user_id, safe=""), json={"status": status})
        if (await self.user(user_id)).get("status") != status:
            raise ControllerError("UniFi did not confirm the badge status.")

    async def users(self):
        seen = {}
        total = None
        async with asyncio.timeout(30):
            for page in range(1, 1001):
                body = await self.request("GET", "/users", params={"page_num": page, "page_size": 100},
                                          timeout=aiohttp.ClientTimeout(total=12))
                users = body["data"]
                pagination = body["pagination"]
                if not isinstance(users, list) or pagination["page_num"] != page:
                    raise ControllerError("UniFi returned an invalid user page.")
                page_total = pagination["total"]
                if type(page_total) is not int or page_total < 0 or total not in (None, page_total):
                    raise ControllerError("UniFi directory changed during synchronization.")
                total = page_total
                for user in users:
                    user_id = user["id"]
                    if not isinstance(user_id, str) or not user_id or user_id in seen:
                        raise ControllerError("UniFi returned an invalid or duplicate user.")
                    seen[user_id] = user
                if len(seen) == total:
                    return seen.values()
                if not users or len(seen) > total:
                    break
        raise ControllerError("UniFi returned an incomplete directory.")

    async def scans(self, since, reader_id, door_id):
        scans = []
        # Read recent door-opening logs only while the kiosk awaits a scan.
        for page in range(1, 11):
            body = await self.request("POST", "/system/logs",
                                      params={"page_num": page, "page_size": 100},
                                      json={"topic": "door_openings", "since": int(since)},
                                      timeout=aiohttp.ClientTimeout(total=5))
            hits = body["data"]["hits"]
            if not isinstance(hits, list):
                raise ControllerError("UniFi returned invalid reader logs.")
            scans.extend(scan for hit in hits if (scan := parse_scan(hit, reader_id, door_id)))
            if LOG.isEnabledFor(logging.DEBUG):
                # Report only device and door targets, never actor or card identifiers.
                for hit in hits:
                    try:
                        source = hit["_source"]
                        event = source["event"]
                        if (event["type"] != "access.door.unlock"
                                or source["authentication"]["credential_provider"] != "NFC"
                                or event["published"] / 1000 <= since):
                            continue
                        targets = [(target.get("type"), target.get("id")) for target in source["target"]
                                   if target.get("type") in {"door", "UAH", "UAR", "UAH_ULTRA", "device"}
                                   or target.get("id") == reader_id]
                        LOG.debug("Recent NFC event: result=%s targets=%s; matches kiosk scan=%s",
                                  event.get("result"), targets, parse_scan(hit, reader_id, door_id) is not None)
                    except (KeyError, TypeError, AttributeError, ValueError):
                        LOG.debug("Skipped malformed event during reader diagnostics")
            if not hits or len(hits) < 100 and ("total" not in body or body["total"] <= page * len(hits)):
                return sorted(scans, key=lambda scan: scan.timestamp)
        raise ControllerError("The reader log window contains too many events.")


class HubRefresh:
    """Optional UniFi OS session, isolated from the official Developer API.

    Internal paths and topology shape follow hjdhjd/unifi-access:
    src/transport/auth.ts, src/client/client.ts, src/devices/endpoints.ts.
    Alias-only writes are an experiment, not a documented synchronization command.
    """

    def __init__(self, settings):
        host = urlsplit(settings["controller_url"]).hostname
        authority = "[" + host + "]" if ":" in host else host
        self.origin = "https://" + authority
        self.username = settings.get("sync_username", "")
        self.password = settings.get("sync_password", "")
        self.verify_ssl = settings.get("sync_verify_ssl", True)
        self.reader_id = settings.get("reader_id", "")
        self.cookie = None
        self.csrf = None
        self.retry_after = 0
        self.lock = asyncio.Lock()

    async def login(self, session):
        if not self.username or not self.password:
            raise ControllerError("Configure the local UniFi sync username and password.")
        if monotonic() < self.retry_after:
            raise ControllerError("Internal login is in cooldown after a failed attempt.")
        # One login attempt per minute at most, including failed TLS handshakes.
        self.retry_after = monotonic() + 60
        headers = {}
        async with session.get(self.origin + "/", ssl=self.verify_ssl,
                               allow_redirects=False) as response:
            if response.status == 429 or response.status >= 500:
                raise ControllerError(f"UniFi OS root returned HTTP {response.status}.")
            if 200 <= response.status < 300 and response.headers.get("X-CSRF-Token"):
                headers["X-CSRF-Token"] = response.headers["X-CSRF-Token"]
        async with session.post(
            self.origin + "/api/auth/login", ssl=self.verify_ssl,
            allow_redirects=False, headers=headers,
            json={"username": self.username, "password": self.password,
                  "rememberMe": True, "token": ""}
        ) as response:
            if not 200 <= response.status < 300:
                raise ControllerError(f"UniFi OS login returned HTTP {response.status}.")
            token = response.cookies.get("TOKEN")
            csrf = response.headers.get("X-Updated-CSRF-Token") or response.headers.get("X-CSRF-Token")
            if not token or not csrf:
                raise ControllerError("UniFi OS login did not return a session cookie and CSRF token.")
            self.cookie = "TOKEN=" + token.coded_value
            self.csrf = csrf
        self.retry_after = 0
        LOG.debug("Internal UniFi OS session established")

    async def request(self, session, method, path, **kwargs):
        async with session.request(
            method, self.origin + "/proxy/access/api/v2" + path,
            ssl=self.verify_ssl, allow_redirects=False,
            headers={"Cookie": self.cookie, "X-CSRF-Token": self.csrf},
            **kwargs
        ) as response:
            if response.status == 401:
                self.cookie = self.csrf = None
            if not 200 <= response.status < 300:
                raise ControllerError(f"Internal Access API returned HTTP {response.status}.")
            return await response.json()

    @staticmethod
    def hubs_from_topology(body):
        # Access has two result-envelope dialects: a string code or a
        # numeric code accompanied by codeS. Judge success by the symbolic code.
        if not isinstance(body, dict):
            raise ControllerError(f"Unexpected Access topology: root type={type(body).__name__}.")
        code = body.get("code")
        symbolic = body.get("codeS") if "codeS" in body else code
        valid = (isinstance(code, (int, float)) and not isinstance(code, bool)
                 if "codeS" in body else isinstance(code, str))
        if not valid or symbolic != "SUCCESS":
            # Do not dump topology, messages, headers, or session material.
            safe_code = symbolic if isinstance(symbolic, str) and (
                symbolic == "SUCCESS" or
                (symbolic.startswith("CODE_") and symbolic.isascii()
                 and symbolic.replace("_", "").isalnum() and len(symbolic) <= 80)
            ) else "<missing or unknown>"
            numeric = code if type(code) in (int, float) else None
            raise ControllerError(
                f"Access topology result not successful: code={safe_code}, "
                f"numeric_code={numeric}, code_type={type(code).__name__}, "
                f"codeS_present={'codeS' in body}, data_type={type(body.get('data')).__name__}."
            )
        if not isinstance(body.get("data"), list):
            raise ControllerError(
                f"Unexpected Access topology payload: data_type={type(body.get('data')).__name__}."
            )
        LOG.info("Internal Access topology received: %d building record(s); envelope=%s",
                 len(body["data"]), "native" if "codeS" in body else "string-code")
        hubs = {}

        def read_groups(location):
            if not isinstance(location, dict):
                return
            for group in location.get("device_groups") or []:
                if not isinstance(group, list):
                    continue
                for device in group:
                    if not isinstance(device, dict):
                        continue
                    capabilities = device.get("capabilities")
                    if not isinstance(capabilities, list) or "is_hub" not in capabilities:
                        continue
                    device_id = device.get("unique_id")
                    alias = device.get("alias")
                    if (not isinstance(device_id, str) or not device_id
                            or len(device_id) > 128 or not isinstance(alias, str)
                            or not (device.get("is_managed") is True or device.get("is_adopted") is True)):
                        continue
                    hubs[device_id] = device

        for building in body["data"]:
            if not isinstance(building, dict):
                continue
            read_groups(building)
            for floor in building.get("floors") or []:
                if not isinstance(floor, dict):
                    continue
                read_groups(floor)
                for door in floor.get("doors") or []:
                    read_groups(door)
        return hubs

    @staticmethod
    def alias_write_result(body, device_id, alias):
        """Interpret a bare device echo or an explicit Access success envelope.

        A successful result does not imply a configuration change or hub sync.
        Log only protocol metadata, never the response document.
        """
        if not isinstance(body, dict):
            raise ControllerError(f"Unexpected hub write response: root_type={type(body).__name__}.")
        envelope = "code" in body or "codeS" in body
        record = body
        if envelope:
            code = body.get("code")
            symbolic = body.get("codeS") if "codeS" in body else code
            valid = (type(code) in (int, float) if "codeS" in body
                     else isinstance(code, str))
            if not valid or symbolic != "SUCCESS":
                safe_code = symbolic if isinstance(symbolic, str) and (
                    symbolic.startswith("CODE_") and symbolic.isascii()
                    and symbolic.replace("_", "").isalnum() and len(symbolic) <= 80
                ) else "<missing or unknown>"
                raise ControllerError(
                    f"Hub write result not successful: code={safe_code}, "
                    f"numeric_code={code if type(code) in (int, float) else None}, "
                    f"code_type={type(code).__name__}, codeS_present={'codeS' in body}."
                )
            record = body.get("data")

        if isinstance(record, dict):
            returned_id = record.get("unique_id", record.get("id"))
            if returned_id is not None and returned_id != device_id:
                raise ControllerError("Hub write returned a different device ID.")
            if "alias" in record and record["alias"] != alias:
                raise ControllerError("Hub write returned a different alias.")
            if returned_id == device_id and "alias" in record:
                return "device echo"
        if envelope:
            return f"success envelope; data_type={type(record).__name__}; no complete echo"
        raise ControllerError(
            "Unrecognized hub write response: "
            f"unique_id_present={'unique_id' in body}, id_present={'id' in body}, "
            f"alias_present={'alias' in body}, data_type={type(body.get('data')).__name__}, "
            f"field_count={len(body)}."
        )

    async def refresh(self):
        # Serialize batches, not activation or other Developer API operations.
        async with self.lock:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5),
                cookie_jar=aiohttp.DummyCookieJar(),
            ) as session:
                if not self.cookie or not self.csrf:
                    await self.login(session)
                try:
                    body = await self.request(session, "GET", "/devices/topology4")
                except ControllerError:
                    if self.cookie is not None:
                        raise
                    await self.login(session)
                    body = await self.request(session, "GET", "/devices/topology4")
                hubs = self.hubs_from_topology(body)
                if not hubs:
                    raise ControllerError("Internal topology contains no managed hub records.")
                online = [(key, device) for key, device in hubs.items()
                          if device.get("is_online") is not False and not device.get("is_rebooting")]
                online.sort(key=lambda item: item[0] != self.reader_id)
                LOG.info("Hub refresh discovery: %d managed, %d available, kiosk hub=%s",
                         len(hubs), len(online),
                         "available" if any(key == self.reader_id for key, _ in online)
                         else "unavailable" if self.reader_id in hubs else "not found")
                skipped = len(hubs) - len(online)
                limit = asyncio.Semaphore(4)

                async def write(device_id, device):
                    async with limit:
                        try:
                            if not self.cookie or not self.csrf:
                                raise ControllerError("Internal session expired.")
                            result = await self.request(
                                session, "PUT", "/device/" + quote(device_id, safe="") + "/configs",
                                json={"alias": device["alias"]},
                            )
                            outcome = self.alias_write_result(result, device_id, device["alias"])
                            LOG.info("Hub alias refresh accepted for device %s (%s)", device_id, outcome)
                            return True
                        except ControllerError as err:
                            LOG.warning("Hub alias refresh not confirmed for device %s: %s", device_id, err)
                        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                            LOG.warning("Hub alias refresh not confirmed for device %s: %s", device_id, type(err).__name__)
                        return False

                results = await asyncio.gather(*(write(key, device) for key, device in online))
                return sum(results), len(online), skipped

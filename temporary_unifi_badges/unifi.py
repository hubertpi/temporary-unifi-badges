"""UniFi Access Developer API client."""

import asyncio
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp


from badges import ControllerError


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

    async def request(self, method, path, **kwargs):
        try:
            async with self.session.request(
                method, self.base + path, headers=self.headers,
                ssl=self.verify_ssl, allow_redirects=False, **kwargs
            ) as response:
                if response.status != 200:
                    raise ControllerError(f"UniFi returned HTTP {response.status}.")
                body = await response.json()
                if not isinstance(body, dict) or body.get("code") != "SUCCESS":
                    raise ControllerError("UniFi rejected the request.")
                return body
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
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
            if not hits or len(hits) < 100 and ("total" not in body or body["total"] <= page * len(hits)):
                return sorted(scans, key=lambda scan: scan.timestamp)
        raise ControllerError("The reader log window contains too many events.")

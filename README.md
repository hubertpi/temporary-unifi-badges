# Temporary UniFi Badges

This Home Assistant add-on lets employees issue and test reusable Visitor and Contractor badges at a local tablet. It manages regular UniFi Access users with pre-enrolled cards and existing access policies. SQLite stores the badge directory, leases and audit history in `/data/badges.sqlite3`. The expiry worker runs independently of Home Assistant Core.

## Install from the Add-on Store

1. In Home Assistant, open **Settings → Add-ons → Add-on Store** (called **Marketplace** in newer versions). Open **Repositories** from the menu and add `https://github.com/hubertpi/temporary-unifi-badges`.
2. Open **Temporary UniFi Badges** and choose **Install**. The store uses the version in `temporary_unifi_badges/config.yaml`. Later GitHub releases appear there as add-on updates once the version changes.
3. Set the local Access API origin, typically `https://<controller>:12445`, and an Access API token with User & Group edit and System Log view permissions. Leave certificate verification enabled when the controller certificate is trusted. Keep tokens in Supervisor configuration and protect backups.
4. Start with **Serve kiosk**, **Manage badges** and **Verified reader** off. This starts directory synchronization. Use **Open Web UI** on the add-on page to inspect the kiosk through Home Assistant Ingress. The add-on log reports directory failures.
5. For tablet access, allow it to reach the selected host port on the HA server. An optional reserved IPv4 address can limit direct access to one tablet. Place a certificate and key under Home Assistant's `/ssl` directory, trusted by the tablet and valid for the kiosk hostname. Enter the filenames, tablet IP and a four-digit pairing PIN (leading zeros are allowed). Enable **Serve kiosk**, start the add-on and pair on the tablet. The default URL is `https://<kiosk-host>:8443/`. Change the external port through the add-on's **Network** settings. Use LAN access and omit this port from WAN forwarding.
6. Set the timezone, employee inactivity timeout and cache interval if needed. The defaults are America/Chicago, 120 seconds and 60 seconds. Complete the reader pilot and handoff in [Migration and rollback](MIGRATION.md) before enabling production management.

For direct access, the add-on accepts local source addresses. If configured, the tablet IPv4 address restricts this further. Use a direct LAN connection. The tablet receives a Secure, HttpOnly cookie after pairing. A random installation secret protects the cookie independently of the PIN and persists across restarts. Changing the PIN requires pairing again. Five failed pairing attempts trigger a five-minute cooldown. When upgrading from 1.0.12 or earlier, replace the old pairing code with four digits and pair again. Every badge-changing request also requires a fresh successful employee NFC scan.

## Test through Home Assistant Ingress

Open the add-on and choose **Open Web UI**. Ingress uses Home Assistant authentication. For a read-only rehearsal before cutover, leave **Manage badges** off. Enter the exact UniFi account name of the spare badge in **Ingress pilot badge name** to show the reader check. After cutover, every managed badge can use the same employee NFC workflow in Ingress and on the direct kiosk. The direct kiosk listener can stay off during the Ingress test.

To test activation or deactivation from Ingress before tapping an employee badge, set **Ingress test administrator ID** to the Home Assistant user ID of your test administrator and enable **Allow Ingress test bypass**. **Bypass for test** performs the requested operation and records the HA user in the audit history. Activation still uses the selected expiry. The direct kiosk, expiry changes and other Ingress users still require employee NFC. Switch the checkbox off after the test.

## Choose or change the reader

Open the add-on's **Configuration** tab. Set **Reader ID** to the UA-Ultra device ID and **Logical door ID** to that device's linked location ID. The UniFi Access Developer API device inventory at `GET /api/v1/developer/devices` exposes the device ID and `location_id`. Match the device by its alias and model in UniFi Access. Manage employee access to that door in UniFi. A fresh NFC grant for an active regular employee account authorizes the requested badge operation. Numbered temporary badge accounts cannot authorize operations.

When moving to another reader, turn **Verified reader** off, save the replacement reader and door IDs, and restart the add-on. Verify the new reader using the physical checks in the migration guide before turning **Verified reader** back on. Expiration can continue while kiosk issuance is paused.

The installed Access controller returned documented NFC door-opening events with actor, grant result, timestamp, event ID and reader/door targets. The published Developer API WebSocket examples cover device notifications such as doorbells and remote unlocks. They did not establish a usable NFC authorization event. This version reads the documented `door_openings` system log once per second only during the scan prompt. It requires both configured IDs, a fresh NFC log and a unique event ID. It does not retain raw card identifiers. Read access to logs and a spare-card pilot are required before setting **Verified reader**. [Access API documentation location](https://community.ui.com/questions/Can-ubiquity-send-nofications-info-to-external-systems-on-events-like-door-access/512d77f5-f183-4238-9506-c2c1de26f8a6)

## Fully Kiosk Browser

Set the direct local HTTPS address as the Start URL. Launch at boot, lock orientation to landscape, use fullscreen/immersive mode and hide the address bar and navigation controls. Preserve browser cookies across reloads so pairing survives a tablet restart. The kiosk shows the catalog from its local database, returns home after inactivity and reconnects after Wi-Fi returns. Confirm the tablet trusts the kiosk certificate before locking down the browser.

## Administration and tests

Set **Log level** in the add-on configuration: `debug`, `info` (default), `warning`, or `error`. Restart the add-on after changing it. Debug logs include HTTP status/timing and recent NFC reader/door matching; info records startup, authorization, activation, verification and revocation. Tokens, PINs, raw card credentials and HTTP payloads are not logged. Device IDs and temporary badge names are administrative data. Check the add-on log for synchronization problems and unresolved revocations. From a HA OS host shell with Docker access, run `docker exec addon_<repository-slug>_temporary_unifi_badges python /app/migration.py diagnostics` to view pending revocations and the last 100 history entries. Treat this output as administrative data. The command reads the add-on's local database.

Run automated tests from the repository root after installing the add-on requirements and ensuring the host has IANA timezone data. `python -m unittest discover -s tests -v`. The legacy Home Assistant component files are retained while the deployed pilot is being migrated.

### Experimental hub refresh

Enable **Experimental hub refresh** to compare physical badge readiness with normal activation. Configure a dedicated local UniFi OS account with Access device configuration permissions (not a cloud SSO/MFA login). The internal API uses HTTPS port 443 on the same controller hostname as the official API URL. Keep internal TLS verification enabled; use a trusted certificate and matching hostname. Disabling this independent check accepts an unverified controller and risks exposing the password to interception.

After confirmed activation, the add-on uses a separate authenticated session to discover managed hub-capable hardware through the internal Access topology API. It reapplies each available hub's existing alias with up to four concurrent requests, prioritizing the kiosk reader. Offline or rebooting hubs are skipped. No name, access policy, credential assignment, lock rule or reboot change is intended. The UI does not wait for the experiment, and a failed write does not undo activation.

This is an undocumented configuration-write experiment, not a proven force-sync command. Test during a suitable maintenance window because undocumented configuration writes may have side effects. Disable the option to restore normal activation. Compare physical scan readiness against a baseline with the option off. Logs report accepted alias writes, not confirmed hub synchronization. The official API remains the sole path for badge management.

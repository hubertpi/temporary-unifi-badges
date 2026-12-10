## 1.0.19

- Recognize both direct device echoes and explicit successful Access result envelopes for experimental hub alias writes.
- Distinguish acknowledged requests from device echoes, rejected result codes and unrecognized responses without logging sensitive payloads.
- Leave the actual experiment and normal badge management unchanged.

## 1.0.18

- Accept both known UniFi Access topology result-envelope dialects instead of requiring a numeric code of 200.
- Log safe topology response diagnostics and discovered hub counts, including whether the kiosk hub is available. No credentials or response payloads are logged.
- Leave alias-only refresh and the normal badge activation workflow unchanged.

## 1.0.17

- Replace the ineffective credential alias experiment with opt-in hub alias refresh through the internal UniFi OS API, using a separate local account session.
- Discover managed hubs from topology, prioritize the kiosk reader and dispatch up to four alias-only writes concurrently after confirmed activation. No intentional access, name, lock-rule or restart changes.
- Report accepted writes and skipped devices; these are not proof of synchronization. Preserve the normal official API flow and existing UI.

## 1.0.16

- Replace the solid scan indicator bar with a wider, soft pulsing edge glow that fades into the screen. Preserve visitor blue and contractor gold.

## 1.0.15

- Fix Ingress POST validation using a per-user CSRF token instead of mandatory browser Fetch Metadata headers; keep direct HTTPS security unchanged.
- Pulse the right screen edge while waiting for a physical NFC scan; acknowledge a matched event before additional validation.
- Poll reader events more frequently during a scan, with slower retries on failures.
- Add an opt-in, non-blocking credential alias refresh experiment after confirmed activation. No access policies or card assignments are changed; hub synchronization is unconfirmed.

## 1.0.14

- Add configurable debug, info, warning and error logging with timestamps, transaction results, API status/timing and NFC reader/door diagnostics.
- Report meaningful HTTP and empty-response errors in the kiosk instead of JSON parsing exceptions.
- Preserve the existing authorization and badge management workflow.

## 1.0.13

- Use a four-digit tablet pairing PIN and numeric keyboard. Existing installations must configure a new PIN and pair the tablet again.
- Protect persistent HTTPS session cookies with a random installation secret; changing the PIN invalidates old cookies.
- Throttle failed pairing attempts with a five-minute cooldown after five failures.
- Keep existing HTTPS certificate configuration and employee NFC authorization unchanged.

## 1.0.12

- Show a dedicated authorization failure screen with Retry and Back when an employee scan is denied.

## 1.0.11

- Show a checking state while unavailable badge statuses are being loaded.
- Keep still-recent confirmed statuses visible during refresh failures and preserve fresh badge changes during a concurrent directory refresh.

## 1.0.10

- Match the deactivation confirmation text size to activation.
- Carry the subtle gold accent through contractor scan and result screens.

## 1.0.9

- Enlarge the selected badge name on the employee scan screen and the Badge Activated message.
- Check cached badges individually at startup and when full directory sync fails.

## 1.0.8

- Use UniFi's NFC access decision at the selected reader and door to authorize employees. Remove the separate list of employee IDs from the add-on settings.

## 1.0.7

- Allow normal employee NFC authorization for every managed badge through Ingress once badge management is enabled.
- Allow the selected Home Assistant administrator to bypass NFC for test activation and deactivation of any managed badge in Ingress.

## 1.0.6

- Refresh the open badge list from the add-on cache so it recovers automatically after UniFi reconnects.

## 1.0.5

- Add a configurable activation bypass for the selected pilot badge in authenticated Home Assistant Ingress.
- Add a muted gold accent to contractor badge selection and its calendar.

## 1.0.4

- Add a badge icon to the Home Assistant app listing.
- Clarify which badge to scan for the pilot reader check.

## 1.0.3

- Add a read-only employee NFC check to the configured Home Assistant Ingress pilot badge.
- Explain when badge changes are paused and show Test reader in place of Activate during the read-only pilot.

## 1.0.2

- Add Home Assistant Ingress for a single configured pilot badge. Ingress uses the signed-in Home Assistant user and still requires employee NFC authorization for badge changes.
- Make direct-LAN tablet IP restriction optional.

## 1.0.1

- Wait for the next controller timestamp boundary before asking the employee to scan. This accommodates the second-resolution NFC timestamps observed on the installed Office Closet UA-Ultra.

## 1.0.0

- First Home Assistant Add-on Store version, with the existing branded kiosk, standalone SQLite-backed badge management, configurable reader and NFC verification.

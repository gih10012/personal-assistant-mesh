# Active signed configuration consumers

`await new TrustedRuntimeConfig(context).load(originalWorkConfig)` returns
`{dataVersion, work, liveviewEvent}` or null when there is no installed file.
Signature, complete byte hash, schema, original node or identity failure throws;
the caller must retain its current configuration and original journal.

The only source is the original UpdateDB active pointer and original pinned
trust. The consumer re-verifies active_json, reads the exact immutable artifact,
checks its full size/hash and rechecks that pointer/trust did not change across
capture. It never reads pending data or creates a new trust root. A locally
approved signed rollback is readable; the existing updater still retains its
highest anti-downgrade watermark for network admission.

Publish a config artifact at the fixed logical path `config/runtime.json`:

```json
{
  "format": "amita-trusted-runtime/1",
  "node_id": "ORIGINAL_NODE",
  "mesh_id": "ORIGINAL_MESH",
  "authority_id": "ORIGINAL_AUTHORITY",
  "session_id": "ORIGINAL_MEMBER_SESSION",
  "resource_url": "https://OWNER-APPROVED-ROUTE/phone/node",
  "liveview_event": "PROGRESS"
}
```

Use a stable HTTPS origin under owner control for `manifest_url` in the
enrollment update trust. A trust document may also specify up to two distinct
`alternate_manifest_urls` with the same exact manifest path. After a failed
fetch the updater tries the next enrolled route within its existing time and
byte budgets. The phone verifies the release with the original pinned signing
key and requires all download URLs in a release to use one enrolled origin.
An already enrolled phone that knows only a retired origin needs a one-time
trusted configuration update. Keep the original node, member session and
operation journal while replacing the route.

Only the route and recognized LiveView presentation scenario may vary; node,
mesh, authority and member session must equal the existing WorkConfig. Extra
keys are refused, including owner_enabled, enabled, screen_capture, permissions,
credentials or commands. This presentation value never requests an entitlement
or grants local owner control. It does not authorize screenshots, start work or
replay an unknown. There are no real identity values in this example.

Root applies `result.work` to the existing WorkClient/SelfMaintenance transport
at a safe request boundary. Replace only config, retaining original record,
operation, receipt, invocation and pending IDs. ControlRuntime must retain its
separate control-session identity when adopting the member's trusted route;
do not pass its independent session as the member baseline or reset its journal.
Its current configureFromMember route-change restriction is a separate Root
integration step. The screen-share receiver reads the changed active data
version from EntryAbility and adopts the signed route at an idle foreground
boundary. An in-flight stream keeps its original route and original allocation.
The pending control, pull and operation records remain with the same control
session. Apply liveviewEvent as display metadata while preserving the owner's
existing enabled/capture/gesture grants and actual system eligibility.

The scheduled maintenance receiver uses the same signed route to inspect or
finish a settlement for a result the authority already acknowledged. It retains
the original operation, receipt and invocation, and writes the observation to
the maintenance journal. The foreground journal stays read-only during this
callback. This path does not claim work, invoke native tools or upload result bytes.

The same system callback can drain the existing phone chat outbox for up to
18 seconds and confirm up to two queued messages per pass. Both processes pin
the original conversation route before sending, keeping event IDs, timestamps
and attachment IDs. The background process reads only attachments already
imported into the app's private chat store. Chunk offsets and message receipts
use the existing authority API. The foreground owns the conversation file and
reconciles confirmed messages against the original event feed. The callback
records `queued_chat_confirmed` when it obtains an original send receipt.
System scheduling controls when the callback runs.

The shared InstalledConfig helper has only two allowed paths: runtime.json and
the existing PhoneFeatures `config/native-distribution.json`. NativeUpgrade's
existing `openOwnerDistributionLink(raw)` remains callable on the original UI
path, but now also requires those provided bytes to equal the currently active
signed distribution config. `openConfiguredDistributionLink()` is an optional
convenience. Both support agc-invitation-test and agc-designated-device and only
request a system/browser confirmation flow. Neither checks account eligibility,
proves HAP installation, grants silent updates or establishes a Profile lifetime.

This leaf's pure TypeScript checks exercise schema/identity/channel rejection.
They do not replace Root's real SDK import/compile or device/network acceptance.

# AMITA phone update endpoint

The Cloudflare worker serves the phone's signed runtime configuration and its
manifest at a stable HTTPS origin. An example endpoint is
`https://updates.example.com`. It checks the existing phone update
bearer by digest. The phone verifies the manifest with its enrolled RSA key
and checks the downloaded artifact's SHA-256 before installing it.

Use `assistant_mesh.phone_updates` on the owner's machine to sign a new
monotonically versioned release for this origin. Preserve the node, mesh,
authority and member session in `config/runtime.json`. Verify the release with
the existing enrolled public key before deploying `worker.mjs` via Wrangler.
Pass the original update bearer digest, signed envelope, route artifact bytes
and artifact digest as private deployment settings. Keep the bearer, signing
key and identity-bound deployment files outside the repository. For further
small UTF-8 artifacts the optional private `PHONE_UPDATE_ADDITIONAL_ARTIFACTS`
maps their SHA-256 hashes to exact text. The Worker checks the requested digest
before returning its bytes. Keep the complete map within 4 KiB.

For migration, import the new update trust on the original device. Keep the
phone node credential and existing app data. The publisher-generated trust
enables updates. The current Worker serves update traffic independently of the
old VPS. The stable `/phone/node` route accepts an owner-configured
`PHONE_NODE_AUTHORITY` with the recovered authority's exact HTTPS endpoint.
It forwards the original JSON bytes and node bearer once. The recovered
authority verifies the bearer, session and action. An unset route returns
`503 phone_authority_offline`. A redirect or transport error returns
`503 phone_authority_unconfirmed`, leaving reconciliation to the original
operation ID. Verify a phone-to-authority round trip after binding production.

Tokyo's outbound tunnel registers its currently connected URL through
`PUT /_amita/phone-origin`. The publisher uses a scoped bearer kept on Tokyo.
The Worker keeps its digest and the active target in the `PHONE_ROUTE` Durable
Object. Registration probes the tunnel's dedicated readiness endpoint before
committing an increasing sequence. Retrying the same sequence and target is
idempotent. An older registration cannot replace a newer target. The user's
phone keeps the original public origin and credentials across tunnel changes.

`amita-phone-route-publish.timer` runs the publisher every 20 seconds. It reads
the real systemd invocation ID and the corresponding tunnel readiness logs,
then saves the registration intent locally before publishing. The publisher
shares a directory with its owner-only config, token and `route-state.json`.
Retain that directory across service upgrades so publication sequence and
pending intent survive restarts.

The separate Tokyo mirror serves the same release through
`https://mirror.example.com:80`. Keep the `https` scheme and `:80` port.
Its `amita-phone-update-mirror.service` binds loopback port `17686`. Nginx
forwards only the exact manifest path and hash-addressed artifact paths,
setting the external authority and `X-Forwarded-Proto: https`. The mirror
loads the original bearer digest and public signing key from its own private
config. Use the offline publisher separately for each origin with the same
release number and artifact bytes. Only the signed download URLs vary.

The 0.7.4 client can import a trust document with Cloudflare as the primary
route and Tokyo as the alternate. It compares path, kind, size and hash
across verified manifests and can keep reconciling a previously started
system download by its original ID. The private combined trust document is
`~/.local/state/amita-cloudflare/amita-phone/trusted-update-config-with-mirror.json`.

Data version `2026120401` formerly served on both update origins. Its signed
`config/runtime.json` directs business and screen control requests to the
Tokyo HTTPS endpoint and preserves the enrolled node, mesh, authority and
session. The Tokyo route accepted the original control session from a default
HTTP client. The Cloudflare business route returned 403 to that client. The
Cloudflare update release was verified using a browser User-Agent. Both update
origins served the same signed runtime artifact. Device adoption and native
control remain to be observed. The screen component in 0.7.4 loads signed
routing on process startup.

Data version `2026120501` previously served at both enrolled update origins. It changes
only `config/runtime.json`'s business `resource_url` to
`https://mirror.example.com/phone/node` on standard HTTPS 443. The phone
still fetches signed data at its existing Cloudflare and Tokyo mirror origins.
Both manifests passed the original-key verification and serve identical
artifact bytes. Authenticated discovery returned the original session on both
80 and 443. Keep the previous port available for members with older data.
The owner reported installing the upgrade, and the original session reconnected
when the owner opened the app once. Data adoption and background dispatch
still need a device receipt.

Data version `2026120601` preserves that `config/runtime.json` and adds
`config/native-distribution.json` to both signed manifests. The new file
selects the private same-signature 0.7.8 Huawei system installation page.
After the phone installs this signed data update, the app's managed wireless
distribution button opens the page for the owner. Both enrolled origins and
both exact artifact hashes were verified using the original phone credential.
Phone adoption and the OS-confirmed installation remain part of device acceptance.

Data version `2026120603` keeps the same business route and selects the signed
0.7.10 package (version code `1000016`). Both enrolled sources serve the same
artifacts. Tokyo's receiver uses the original node credential to record
scheduler observations and the original owner binding for workspace work.
The update link is available through the existing managed distribution page.
The receiver still needs an observation from the real phone running this version.

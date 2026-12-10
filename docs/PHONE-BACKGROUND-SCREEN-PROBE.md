# Source admission for one background screen-start probe

This diagnostic joins an authenticated Source request with the handset's
existing WorkScheduler callback. The phone invokes the native screen-start
API and records only its state and cleanup codes. Ordinary GUI Registry
availability continues to use the original foreground/service presence.
System privacy consent and native startup still require retail-handset evidence.

The original requesting worker must hold a live task lease and an exact current
owner-approved `inspect` grant on the enrolled phone's existing GUI capability.
The Source rechecks the owner's standing screen reception setting. The phone
respects its existing local reception pause and requests actual system consent
at the native API. The diagnostic requires no separate on-device approval.
Grant requests/approval still use the existing Registry routes; their current
GUI-availability requirements apply. Prepare this grant before leaving the
foreground. Its scope includes task ID/epoch, original operation ID, original
GUI control session, purpose `screen_capture_start_probe` and SHA-256 of the
exact input. The Registry grant additionally binds requester, capability and
capability epoch. A normal `screen_share` grant does not cover this probe.

Use `assistant_mesh.phone_screen_probe.selection_for` to construct the exact
selection. Its JSON input is fixed:

```json
{"command":"screen_capture_start_probe","format":"amita-phone-screen-start-probe/1","timeout_ms":10000}
```

The contract is video-only native start/state/stop/release diagnostics. It
permits no audio, frames, app launch, input, keepalive or replacement task.

1. The authenticated worker posts to `/v1/phone/screen-probe/request` with
   `operation_id`, `task_id`, `task_epoch`, `selection` and `expires_at`.
   Requested expiry is at most 120 seconds away and is reduced to the original
   task, exact owner grant and pool deadlines. Registration persists one exact
   request in the incumbent Store and does not reserve or start anything.
2. A future real `onWorkStart` callback, using the original Asset credential and
   trusted Source route, calls `/phone/node` action `mesh_screen_probe_pending`
   with only the original GUI `session_id`. It receives at most one exact live
   request, without connecting or advertising GUI readiness. It then calls
   `mesh_screen_probe_window` with `session_id`, `operation_id`, one durable
   `window_id` and `event: "onWorkStart"`. The Source records authenticated
   transport reachability, explicitly not callback attestation, OS permission
   or capture success. This creates one window of at most 30 seconds.
3. The Source reserves the original allocation in the same transaction as the
   callback window and its observation. It checks the original task, owner grant,
   capability and pool. The requesting worker can read
   `/v1/phone/screen-probe/status` with the original `operation_id` and inspect
   the allocation while the phone pulls. A rejected reservation leaves no live
   window, observation or partial allocation.
4. The phone uses the existing `mesh_work_pull` and `mesh_work_report` actions,
   adding `background_probe: {"operation_id": ..., "window_id": ...}` to their
   arguments. The session remains the original GUI session. Pull exposes only
   this operation. Pull/accept/start all repeat the same admission checks in the
   Store writer transaction. Generic allocation-provider or foreground reports
   cannot substitute for this route. Only the original new `start` transition
   returns `execute_once: true`.
5. `event: "onWorkStop"` closes that original window. Duplicate start/window
   requests never extend it. Stop before a delayed start, Source restart or
   installed-policy reload leaves a durable closed tombstone. A new callback ID
   cannot rearm this original operation. Expiry/revocation blocks new effects;
   inspect/unknown/result/settle can reconcile its original receipt through the
   same scoped report route after window closure. A new Source without the
   original private request fails admission closed.

Results use the existing full-result/settlement path. The result blob must be
a JSON object with exactly `format` (the same probe format), `state`,
`start_code`, `state_code`, `stop_code` and `release_code`. State is one of
`started`, `canceled`, `error`, `timeout`, `stopped_before_start`; codes are
signed 32-bit integers or null. No pixel/blob/free-text field is accepted.
Settlement remains provider-reported and requires the original recorded result
and resource-quiescence evidence. A synchronous zero start return is not a
`STARTED` callback or proof of capture.

The original scheduler callback uses the shared cross-process capture lock
and saves its original attempt after `execute_once`. Native code registers
state and error callbacks before StartScreenCapture. It stops and releases on
STARTED, onWorkStop, cancellation, lock, timeout or lost authorization. After
restart, the app recovers the same receipt and retains unknown when cleanup
or results cannot be verified. Foreground screen sharing retains its own
dispatch rules and shares the capture lock.
Acceptance still requires another nonsensitive app or Home visible, real
WorkScheduler callback evidence, owner decision, native state and cleanup on the
actual retail phone. Local Source tests establish only the admission seam.

WorkScheduler controls when the callback begins. Its delay can exceed the
short original grant or task lease. Use the durable route for an unattended
diagnostic that can wait on the original device.
[HarmonyOS deferred tasks](https://developer.huawei.com/consumer/cn/doc/harmonyOS-guides/work-scheduler/)

## Waiting for an unattended callback

The operator can bind an existing `:foreground` pool to the enrolled adapter
with `POST /v1/phone/screen-probe/pool-bind`. Pass the original `node_id` and
current `pool_epoch`. After replacing an expired pool epoch, pass the prior
`binding_epoch` to update that exact binding. The pool must be zero-spend with one
`screen.read.concurrent` session, and the installed adapter must still allow
screen reception. Binding capacity leaves the adapter unavailable for ordinary
GUI work and starts no operation.

The original worker constructs `selection_for` without a grant ID and posts
`operation_id`, `task_id`, `task_epoch` and `selection` to
`/v1/phone/screen-probe/handoff`. The Source reads the owner's private
`screen-probe-handoff-owner.json` next to the installed phone config. Its
`amita-phone-screen-probe-handoff/1` contract binds the original node, GUI
session, worker, task epoch, operation ID, selection digest and finite expiry.
The capacity lease must cover that expiry. No model needs to run for an
operator-created acceptance task claimed for the first time in its private
manual scope. Other workers need a settled native checkpoint before parking.

After the worker releases its lease, the original task waits in
`waiting_remote`. On the original phone's actual WorkScheduler callback, the
Source checks the current Leader, phone and pool before creating a short grant
and reserving the original operation in one transaction. This stage uses the
same phone protocol as 0.7.12. The system still controls the permission prompt.
If the Source accepted the callback, inspect the original operation via
`/v1/phone/screen-probe/status` and read its state-only receipt. If the callback
missed the expiry, cancel through `/v1/phone/screen-probe/cancel` and retain the
original request and any unknown result.

# Opt-in read-only Intent host seam

These files are outside both packaged module trees. They are not included by
either product and must not be copied into a shipping product. A separate
API 26 prototype must stage them alongside the published TaskStatusProjection
module, register AmitaTaskStatusAbility as a nonexported ability with no launch
skills, and wire one local preference snapshot writer after a durable journal
save. This folder intentionally provides no writer, manifest changes, product
selection, SDK invocation, registration, install or signing.

This reader opens only the designated app-local aggregate preference. Until a
separately reviewed staging/writer integration exists it returns unavailable;
there is no read-through to a journal or fallback to live Mesh. There are no
Intent inputs. Output is a status with counts, never task IDs or result text.

## Reproduce the source layout

From this checkout, use a new empty destination. Copy only
`TaskStatusProjection.ts` to `entry/src/main/ets/intentExperiment/` and the three
`.ets` files from `reader/` into its `reader/` subfolder. Do not copy the test.
In the copied projector only, change the type-only WorkProtocol import to
`../core/WorkProtocol`; the reader-to-projector imports stay unchanged.

For an independent API 26 experiment, use a clean unsigned copy of the public
Entry product with a standalone profile (one `default` target for `entry`;
no `phoneime`, empty signing configs). Register only the additional ability
`AmitaTaskStatusAbility` with `srcEntry` pointing at
`./ets/intentExperiment/reader/AmitaTaskStatusAbility.ets` and `exported: false`,
no skills. Retain the Intent declaration's sole background execution mode.
These are staging instructions, not a tested package recipe; they do not
change either checked-in product. Before writing summaries, verify a separate
experiment hook receives the committed journal snapshot after its durable
save succeeds; never publish before save or refresh from stale fallback data.

The optional source materializer now performs this layout from committed Git
objects: `python3 apps/harmonyos/experiments/xiaoyi/stage.py /path/to/new/project`.
It uses the original public Entry sources and their existing permissions,
adds no permission or extension, omits the separate IME module, and adds the
nonexported host only in the copy. The compact summary is written only after
the original journal flush; the projection writer catches its own failures.
This is still an unsigned staging experiment, not an SDK or device result.

The staged summary is trusted only within the process that witnessed the
current journal and summary flushes. Reads fail closed during saves, after a
failure, on process restart, and in any separate host process without that
witness. Persisted bytes alone, including a still-fresh old value, never reopen
the reader. No in-process visibility is promised across OS process boundaries.

# Explicit owner media routing

Related work: PAM-009. This fixes direct owner image/file/video submission;
it does not complete media handoff or the broader communication work.

The frozen core's media enqueue omitted `explicit=True`, so the entrance
adapter treated an authorized media send as an internal notification. The API
returned an ID without an outbox row, and the client reported an unknown result.

`EntranceStore.enqueue_media` now retains the core validation and serialization
and explicitly selects owner delivery. The frozen receiver modules remain
unchanged. Existing internal notification behavior and request deduplication
are preserved.

Validation: `python3 -m unittest tests.test_entrance -q` passed, including an
image enqueue/replay regression that produces exactly one outbox row and no
internal notice/task. The existing receiver was updated through its entrance
adapter. One real owner image, reconciled under its original request identity,
was accepted by iLink after the existing native context refresher ran. Phone
receipt was not independently confirmed at handoff. Private deployment and
operation details remain outside the repository.

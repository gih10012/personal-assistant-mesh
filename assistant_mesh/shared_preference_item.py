"""Pure projection of a single explicitly scoped general-preference history."""

import re


MAX_REVISIONS = 256
KINDS = ('preference', 'work_convention')
_FIELDS = {'scope', 'item_id', 'kind', 'source_id', 'revision_id', 'parent_revision_id', 'action'}
_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')


def _identifier(value):
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _valid(row, scope, item_id, kind):
    return (type(row) is dict and row.keys() == _FIELDS
            and row['scope'] == scope and row['item_id'] == item_id and row['kind'] == kind
            and _identifier(row['source_id']) and _identifier(row['revision_id'])
            and row['action'] in ('publish', 'revoke')
            and ((row['parent_revision_id'] is None and row['action'] == 'publish')
                 or (_identifier(row['parent_revision_id'])
                     and row['parent_revision_id'] != row['revision_id'])))


def _result(state, reason, *, selected=None, revocation=None):
    return {'state': state, 'reason': reason,
            'selected_revision': dict(selected) if selected is not None else None,
            'retained_revocation': dict(revocation) if revocation is not None else None,
            'authorization_granted': False}


def project_preference_item(*, bound_scope, item_id, kind, verified_revisions,
                            observed_revisions=(), retained_revocation=None):
    """Resolve metadata supplied by an already-authorized caller; no I/O.

    The caller must authenticate complete metadata/provenance before placing it
    in verified_revisions and carry its independently verified retained
    tombstone across calls. Observations cannot stand in for either. This
    function checks chain shape, not authenticity, freshness or authorization.
    An explicit revocation is permanent for this item ID within its scope.
    """
    if (not _identifier(bound_scope) or not _identifier(item_id)
            or kind not in KINDS
            or type(verified_revisions) not in (list, tuple)
            or type(observed_revisions) not in (list, tuple)
            or len(verified_revisions) + len(observed_revisions) > MAX_REVISIONS
            or any(not _valid(row, bound_scope, item_id, kind)
                   for rows in (verified_revisions, observed_revisions) for row in rows)):
        return _result('unknown', 'invalid_evidence')

    if retained_revocation is not None:
        if (not _valid(retained_revocation, bound_scope, item_id, kind)
                or retained_revocation['action'] != 'revoke'):
            return _result('unknown', 'invalid_retained_revocation')
        return _result('revoked', 'retained_revocation', revocation=retained_revocation)

    revisions = {}
    for row in verified_revisions:
        revision = row['revision_id']
        if revision in revisions and revisions[revision] != row:
            return _result('conflict', 'verified_revision_disagreement')
        revisions[revision] = row
    if not revisions:
        return _result('unknown', 'no_verified_revisions')

    children = {}
    for revision, row in revisions.items():
        parent = row['parent_revision_id']
        if parent is not None and parent not in revisions:
            return _result('unknown', 'missing_verified_predecessor')
        if parent in children:
            return _result('conflict', 'forked_verified_chain')
        children[parent] = revision

    revision, visited, revocation = children.get(None), set(), None
    last = None
    while revision is not None and revision not in visited:
        visited.add(revision)
        last = revisions[revision]
        if last['action'] == 'revoke' and revocation is None:
            revocation = last
        revision = children.get(revision)
    if len(visited) != len(revisions):
        return _result('conflict', 'unrooted_verified_chain')
    if revocation is not None:
        return _result('revoked', 'verified_chain_revocation', revocation=revocation)
    if any(revisions.get(row['revision_id']) != row for row in observed_revisions):
        return _result('unknown', 'unverified_revision_observed')
    return _result('visible', 'single_verified_chain', selected=last)

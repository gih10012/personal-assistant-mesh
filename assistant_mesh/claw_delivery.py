"""Direct iLink notification selection and original context renewal."""
import hashlib
import uuid
from types import MethodType

MAX_AUTO_RETRY_AGE = 15 * 60
MAX_RENEWAL_AGE = 5 * 60


def select_send(db, context, now):
    return db.execute("SELECT * FROM outbox WHERE delivery_route='channel' AND "
        "(status='pending' OR (status='rejected' AND retry_count<1 "
        "AND created>=? AND COALESCE(context_version,'')!=?)) ORDER BY created LIMIT 1",
        (now - MAX_AUTO_RETRY_AGE, context.get('version', ''))).fetchone()


def prepare_send(state, term):
    # Same original term, witness, Store and prepare/bind boundary.
    with state.store.transaction() as db:
        account, now = state.witness._current(db, term['holder'], term, admission=True)
        context = state.store._meta(db, 'owner_context', {})
        row = select_send(db, context, now)
        if row is None:
            return None
        result = dict(row)
        rejected = row['status'] == 'rejected'
        result['client_id'] = 'mesh-' + uuid.uuid4().hex if rejected else row['client_id']
        result['context_token'] = context.get('token')
        result['context_version'] = context.get('version', '')
        identity = {'authority': account['canonical_authority'], 'outbox_id': row['id'],
                    'client_id': result['client_id']}
        operation = state._prepare(db, term, 'send', identity, result, now)
        db.execute("UPDATE outbox SET status='submitting',client_id=?,context_version=?,"
                   'retry_count=retry_count+? WHERE id=?', (result['client_id'], result['context_version'],
                                                          int(rejected), row['id']))
        return {'operation_id': operation, 'row': result}


def latest_renewal(db, version):
    """Include retained legacy claims and successors for this exact context."""
    identity = hashlib.sha256((version or 'none').encode()).hexdigest()
    return db.execute('SELECT * FROM renewals WHERE id=? OR id LIKE ? '
                      'ORDER BY created DESC,id DESC LIMIT 1',
                      (identity, identity + '-%')).fetchone()


def claim_renewal(store, node):
    """Replay recent claims; only a new rejection can trigger a later operation."""
    with store.transaction() as db:
        now = store.clock()
        version = store._meta(db, 'owner_context', {}).get('version', '')
        row = latest_renewal(db, version)
        active = row is not None and row['created'] >= now - MAX_RENEWAL_AGE
        # Expiry is not permission to repeat an uncertain native send. A later
        # operation needs a distinct outbox request created after that expiry.
        cutoff = (row['created'] + MAX_RENEWAL_AGE
                  if row is not None and not active else float('-inf'))
        rejected = db.execute(
            "SELECT id FROM outbox WHERE delivery_route='channel' AND status='rejected' "
            "AND retry_count<1 AND created>=? AND created>? "
            "AND COALESCE(context_version,'')=? ORDER BY created,id LIMIT 1",
            (now - MAX_AUTO_RETRY_AGE, cutoff, version)).fetchone()
        if not rejected:
            return None
        identity = hashlib.sha256((version or 'none').encode()).hexdigest()
        if active:
            if row['status'] != 'reserved' or row['node'] != node:
                return None
            identity = row['id']
            marker = row['marker']
        else:
            if row is not None:
                identity += '-' + hashlib.sha256(rejected['id'].encode()).hexdigest()
            request_digest = (identity if row is None else hashlib.sha256(identity.encode()).hexdigest())
            marker = 'ClawBot 自动刷新 mesh-' + request_digest[:24]
            db.execute('INSERT INTO renewals VALUES(?,?,?,?,?)',
                       (identity, node, marker, 'reserved', now))
        request_digest = identity if '-' not in identity else hashlib.sha256(identity.encode()).hexdigest()
        return {'id': identity, 'marker': marker, 'request_id': 'mesh-renew-' + request_digest[:40]}


def install_on_original_channel(api):
    """Bind the new policy to the already-running original authority objects."""
    authority = getattr(api, 'channel_authority', None)
    if authority is None:
        return
    state = authority.state
    if state.store is not api.store or state.witness.store is not api.store:
        raise ValueError('claw_delivery_original_store_required')
    state.channel_prepare_send = MethodType(prepare_send, state)
    api.store.claim_renewal = MethodType(claim_renewal, api.store)

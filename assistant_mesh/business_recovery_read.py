"""Inspect the last observed business ledger over a private loopback API."""

import argparse
from collections import Counter
import contextlib
import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sqlite3
import stat
import time

from .config import private_json, read_secret
from .business_journal import canonical, cell, uncell
from .store import Store, send_status_view, task_status_view


class ObservedLedger(Store):
    def __init__(self, path):
        candidate = Path(path).absolute()
        info = candidate.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o277 or info.st_nlink != 1):
            raise ValueError('observed_ledger_requires_owned_read_only_file')
        for suffix in ('-wal', '-journal'):
            companion = Path(str(candidate) + suffix)
            if companion.exists() and companion.stat().st_size:
                raise ValueError('observed_ledger_requires_standalone_snapshot')
        self.path = candidate
        self.clock = time.time

    @contextlib.contextmanager
    def transaction(self):
        uri = self.path.as_uri() + '?mode=ro&immutable=1'
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            yield db


@contextlib.contextmanager
def _replica_view(config):
    """Open one committed read snapshot and pin its observed watermark."""
    if set(config) != {'replica_database', 'authority', 'incarnation'}:
        raise ValueError('observed_recovery_replica_config_invalid')
    path = Path(config['replica_database']).absolute()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('observed_recovery_private_replica_required')
    identity = config['authority'], config['incarnation']
    with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        row = db.execute('SELECT generation,cursor,head,coverage,manifest FROM replica_sources WHERE authority=? AND incarnation=?',
                         identity).fetchone()
        if row is None or row[1] != row[2] or json.loads(row[3]):
            raise ValueError('observed_recovery_replica_not_caught_up')

        def rows(table, key=None):
            query = ('SELECT payload FROM replica_rows WHERE authority=? AND incarnation=? '
                     'AND table_name=? AND tombstone=0')
            values = (*identity, table)
            if key is not None:
                query += ' AND row_key=?'
                values += (canonical([cell(key)]),)
            for item, in db.execute(query, values):
                content = json.loads(item)
                yield dict(zip(content['columns'], (uncell(value) for value in content['row'])))

        provenance = dict(source='observed_business_replica', live=False,
                          observed_journal_head=row[1], source_generation=row[0])
        yield rows, provenance, json.loads(row[4])['tables']


def local_replica_status(config):
    """Read a caught-up committed view without a connection to its source."""
    with _replica_view(config) as (rows, provenance, _tables):
        recorded_leader = next(rows('leader'), None)
        nodes = [dict(id=node['id'], capabilities=json.loads(node['capabilities']),
                      score=node['score'], seen=node['seen'], online=False) for node in rows('nodes')]
        tasks = dict(Counter(task['status'] for task in rows('tasks')))
        outbox = dict(Counter(notice['status'] for notice in rows('outbox')))
    return dict(provenance, leader=None,
                channel_error={'code': 'production_authority_offline'}, recorded_leader=recorded_leader,
                nodes=nodes, tasks=tasks, outbox=outbox, time=time.time())


def local_replica_lookup(config, route, identity):
    """Read only the owner's original task or notification receipt from the replica."""
    table = {'/v1/task/status': 'tasks', '/v1/notify/status': 'outbox'}[route]
    with _replica_view(config) as (rows, provenance, tables):
        record = next(rows(table, identity), None)
        if record is None:
            return dict(provenance, id=identity, status='unknown', found=False,
                        reason='original_record_not_in_observed_replica')
        if table == 'tasks':
            questions = (q for q in rows('interactions') if q['task_id'] == identity
                         and q['epoch'] == record['epoch'] and q['answer'] is None)
            return dict(task_status_view(record, questions), **provenance, found=True,
                        interactions_covered='interactions' in tables)
        relay = None
        if record['delivery_route'] == 'relay':
            relay = next(rows('notification_relays', identity), None)
            if relay is None:
                return dict(provenance, id=identity, status='unknown', found=True, delivery_route='relay',
                            delivery_verified=False, reason='original_relay_receipt_not_in_observed_replica')
        return dict(send_status_view(record, relay), **provenance, found=True)


def request_handler(ledger, position, token):
    provenance = {'live': False, 'source': 'observed_business_replica',
                  'observed_journal_head': position['observed_journal_head'],
                  'source_generation': position['generation']}

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(8)

        def log_message(self, *_args):
            pass

        def reply(self, status, value):
            body = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'private, no-store')
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            values = self.headers.get_all('Authorization') or []
            return len(values) == 1 and hmac.compare_digest(values[0].encode(), b'Bearer ' + token.encode())

        def do_GET(self):
            if self.path == '/healthz':
                return self.reply(200, {'ok': True, **provenance})
            if self.path != '/v1/status':
                return self.reply(404, {'error': 'recovery_read_route_unavailable'})
            if not self.authorized():
                return self.reply(401, {'error': 'authentication_required'})
            value = ledger.status()
            recorded_leader = value.pop('leader')
            for node in value['nodes']:
                node['online'] = False
            value.update(leader=None, recorded_leader=recorded_leader,
                         channel_error={'code': 'production_authority_offline'})
            return self.reply(200, {**value, **provenance})

        def do_POST(self):
            lookups = {'/v1/task/status': ('id', ledger.task_status),
                       '/v1/notify/status': ('request_id', ledger.send_status)}
            lookup = lookups.get(self.path)
            if lookup is None:
                return self.reply(404, {'error': 'recovery_read_route_unavailable'})
            if not self.authorized():
                return self.reply(401, {'error': 'authentication_required'})
            field, resolve = lookup
            try:
                lengths = self.headers.get_all('Content-Length')
                if lengths is None or len(lengths) != 1 or self.headers.get_all('Transfer-Encoding'):
                    raise ValueError('invalid_body')
                size = int(lengths[0])
                if not 0 < size <= 4096:
                    raise ValueError('invalid_body')
                value = json.loads(self.rfile.read(size))
                if (not isinstance(value, dict) or set(value) != {field}
                        or not isinstance(value[field], str) or not 0 < len(value[field]) <= 200):
                    raise ValueError('invalid_body')
            except (OSError, UnicodeError, ValueError):
                return self.reply(400, {'error': 'invalid_request'})
            try:
                result = resolve(value[field])
            except ValueError:
                return self.reply(404, {'error': 'original_record_unavailable', **provenance})
            return self.reply(200, {**result, **provenance})

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    config = private_json(args.config)
    receipt = private_json(config['receipt'])
    position = receipt.get('observed_checkpoint', {})
    if (receipt.get('format') != 'amita-business-observed-recovery/1'
            or receipt.get('execution_authorized') is not False
            or type(position.get('observed_journal_head')) is not int or type(position.get('generation')) is not int):
        raise ValueError('observed_recovery_receipt_required')
    ledger = ObservedLedger(config['database'])
    with ThreadingHTTPServer(('127.0.0.1', config['port']),
                             request_handler(ledger, position, read_secret(config['token_file']))) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()

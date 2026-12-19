"""Export an empty schema from the current journal-covered business ledger."""
import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile

from .business_checkpoint import CheckpointMismatch, _read_snapshot
from .business_journal import canonical, digest
from .business_recovery import _publish, _schema_statements, _validate_destination
from .business_writer_seal import _coverage


def export_template(database, destination):
    """Preserve the source's trusted DDL without copying any business rows."""
    destination = Path(destination).absolute()
    _validate_destination(destination)
    with _read_snapshot(database) as source:
        _, state, manifest, _, _ = _coverage(source)
        statements = _schema_statements(source, manifest['tables'])
        receipt = {
            'format': 'amita-business-recovery-template/1',
            'authority': state['authority'],
            'incarnation': state['incarnation'],
            'generation': state['generation'],
            'manifest_sha256': manifest['sha256'],
            'schema_sql_sha256': digest(statements),
            'covered_tables': len(manifest['tables']),
        }

    with tempfile.TemporaryDirectory(prefix='.amita-template-', dir=destination.parent) as work:
        candidate = Path(work) / 'schema.sqlite3'
        with closing(sqlite3.connect(candidate)) as target, target:
            target.row_factory = sqlite3.Row
            target.execute('PRAGMA trusted_schema=OFF')
            target.execute('BEGIN IMMEDIATE')
            for _, sql in statements:
                target.execute(sql)
            if _schema_statements(target, manifest['tables']) != statements:
                raise CheckpointMismatch('business_recovery_template_schema_conflict')
        _publish(candidate, destination, 0o400)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True)
    parser.add_argument('--destination', required=True)
    arguments = parser.parse_args(argv)
    try:
        receipt = export_template(arguments.database, arguments.destination)
    except (ValueError, OSError, sqlite3.Error) as error:
        print(canonical({'error': str(error)}))
        return 2
    print(canonical(receipt))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

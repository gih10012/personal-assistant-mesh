"""Attach a locally authenticated worker to its recovery control plane."""

import argparse

from assistant_mesh.codex import Codex
from assistant_mesh.config import private_json
from assistant_mesh.entrance_runtime import EntranceWorker
from assistant_mesh.governance_worker import make_worker
from assistant_mesh.leader_governance import Governance
from assistant_mesh.rolling_worker import run_worker
from assistant_mesh.worker import Worker


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--entrance', action='store_true')
    for option in ('policy', 'governance', 'scope'):
        parser.add_argument('--' + option)
    args = parser.parse_args()
    config = private_json(args.config)
    if args.entrance:
        return run_worker(lambda: EntranceWorker(config, config_path=args.config))
    if not all((args.policy, args.governance, args.scope)):
        parser.error('leader requires --policy, --governance and --scope')
    policy = private_json(args.policy)

    def factory():
        governance = Governance(args.governance, policy)
        worker = make_worker(Worker, Codex, governance, scopes=(args.scope,))
        return worker(config, config_path=args.config)

    return run_worker(factory)


if __name__ == '__main__':
    raise SystemExit(main())

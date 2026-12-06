"""Offline command interface."""
import argparse
import json
import sqlite3
import sys

from . import audit, fixtures, heat_handoff, inputs
from .store import Store


def parser():
    root = argparse.ArgumentParser(prog='digestion_loop')
    root.add_argument('--db', required=True)
    actions = root.add_subparsers(dest='action', required=True)
    init = actions.add_parser('init')
    init.add_argument('--file', help='load a named initial scene from JSON')
    actions.add_parser('demo')
    example = actions.add_parser('fixture')
    example.add_argument('name')
    example.add_argument('--show', action='store_true', help='print seed and requests without loading')
    inspection = actions.add_parser('audit')
    inspection.add_argument('scene', nargs='?')
    inspection.add_argument('--version', type=int)
    for mode in inputs.MODES:
        operations = actions.add_parser(mode).add_subparsers(dest='operation', required=True)
        operations.add_parser('step').add_argument('--file', required=True)
        show = operations.add_parser('show')
        show.add_argument('scene')
        show.add_argument('--version', type=int)
    handoff = actions.add_parser('handoff', help='issue/query heat-table handoffs')
    handoff_actions = handoff.add_subparsers(dest='handoff_action', required=True)
    issue = handoff_actions.add_parser('issue')
    issue.add_argument('--source', required=True, help='sealed run source scene')
    issue.add_argument('--through', type=int, required=True, help='prefix ticks 1..24')
    issue.add_argument('--scene', required=True, help='named independent reactor scene')
    issue.add_argument('--principle', choices=heat_handoff.PRINCIPLES,
                       default=heat_handoff.DEFAULT_PRINCIPLE)
    handoff_show = handoff_actions.add_parser('show')
    handoff_show.add_argument('scene', nargs='?')
    handoff_actions.add_parser('list')
    request = handoff_actions.add_parser('request', help='write a reactor step request file')
    request.add_argument('scene')
    request.add_argument('tick', type=int)
    request.add_argument('--mj', type=int)
    request.add_argument('--key')
    request.add_argument('--operation-id')
    request.add_argument('--out', required=True)
    return root


def execute(args):
    if args.action == 'fixture' and args.show:
        return 0, fixtures.fixture(args.name)
    with Store(args.db, initialize=args.action == 'init') as store:
        if args.action == 'init':
            if args.file:
                return 0, store.load(inputs.read(args.file))
            return 0, {'schema': 1}
        if args.action == 'fixture':
            example = fixtures.fixture(args.name)
            return 0, {**store.load(example['seed']), 'requests': example['requests']}
        if args.action == 'demo':
            return 0, fixtures.demo(store)
        if args.action == 'audit':
            if args.scene is not None:
                result = audit.check(store, args.scene, args.version)
            else:
                scenes = [row[0] for row in store.db.execute('SELECT scene FROM scenario ORDER BY scene')]
                results = [audit.check(store, scene, args.version) for scene in scenes]
                result = {'ok': all(row['ok'] for row in results), 'scenes': results}
            return (0 if result['ok'] else 4), result
        if args.action == 'handoff':
            if args.handoff_action == 'issue':
                return 0, heat_handoff.issue(
                    store, source_scene=args.source, through=args.through,
                    target_scene=args.scene, principle=args.principle)
            if args.handoff_action == 'request':
                return 0, heat_handoff.write_tick_request(
                    store, args.scene, args.tick, args.mj, args.key,
                    args.operation_id, args.out)
            if args.handoff_action == 'show':
                return 0, (heat_handoff.view(store, args.scene)
                           if args.scene else {'handoffs': heat_handoff.list_handoffs(store)})
            return 0, {'handoffs': heat_handoff.list_handoffs(store)}
        if args.operation == 'step':
            return 0, store.step(args.action, inputs.read(args.file))
        return 0, store.show(args.action, args.scene, args.version)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        code, result = execute(args)
    except (ValueError, OSError) as error:
        code, result = 2, {'error': str(error)}
    except sqlite3.Error as error:
        code, result = 3, {'error': str(error)}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == '__main__':
    sys.exit(main())

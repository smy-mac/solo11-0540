"""Regression tests for the quota-bounded batch joint audit.

The scenarios are booked for real through ``Store.step`` (the same write
path as the CLI), then ``audit.batch_check`` allocates a finite quota of
single-tick joint recomputations using signature sharing.  Covers:

* A (cold, two ticks) vs B/C (warm, one tick each) with quota two and one;
* D/E warm accounts whose first ticks differ (acid decay 0 vs 1) but whose
  post-tick business states converge, so the second tick is shared;
* a shift-handover copy where E's tick-2 raw packet number is rewritten to
  D's: physical sharing still happens, but E stops at ``ledger.raw.id``;
* the ``audit --batch PLAN_FILE`` command entry and exit codes.
"""
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from digestion_loop import audit
from digestion_loop.inputs import Rejected, dump
from digestion_loop.store import Store

ROOT = Path(__file__).resolve().parent.parent


def joint_seed(scene, temperature=1, acid=0):
    """All joint accounts start with 4 U tank stock and 4 Sm3 half-methane
    cabinet gas; every other field takes the documented defaults."""
    return {'scene': scene, 'mode': 'run', 'S': 4, 'A': acid, 'T': temperature,
            'V': 4, 'x': '1/2'}


def gas_request(scene, tick, demand=2):
    """A joint tick that only requests 2 Sm3 of gas (run-mode demand)."""
    return {'scene': scene, 'tick': tick,
            'key': f'{scene}-request-{tick}',
            'operation_id': f'{scene}-operation-{tick}',
            'expected_version': tick - 1, 'demand': demand}


def plan_for(*items, quota):
    return {'quota': quota,
            'items': [{'scene': scene, 'version': version}
                      for scene, version in items]}


class BatchAuditTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'batch.sqlite'
        self.store = Store(self.path, initialize=True)
        self.addCleanup(self.store.db.close)

    def book(self, scene, ticks, temperature=1, acid=0):
        self.store.load(joint_seed(scene, temperature, acid))
        return [self.store.step('run', gas_request(scene, tick))
                for tick in range(1, ticks + 1)]

    @staticmethod
    def by_scene(report):
        return {row['scene']: row for row in report['scenes']}

    def write_plan(self, plan, name='batch-plan.json'):
        path = Path(self.temp.name) / name
        path.write_text(json.dumps(plan, ensure_ascii=False), encoding='utf-8')
        return path

    def invoke_cli(self, *args, db=None):
        executable = sys.executable or str(Path('/proc/self/exe').resolve())
        return subprocess.run(
            [executable, '-B', '-m', 'digestion_loop',
             '--db', str(db or self.path), *args],
            cwd=ROOT, capture_output=True, text=True, timeout=20)

    def ledger_dump(self):
        tables = [row[0] for row in self.store.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        snapshot = {}
        for table in tables:
            rows = self.store.db.execute(f'SELECT * FROM {table}').fetchall()
            snapshot[table] = [tuple(row) for row in rows]
        return json.dumps(snapshot, sort_keys=True, default=str)

    # -- A/B/C: quota allocation and the chosen stable principle -------------

    def test_abc_quota_two_shares_warm_pair_then_cold_first_tick(self):
        a = self.book('A', 2, temperature=0)
        b = self.book('B', 1)
        c = self.book('C', 1)

        # The premise from the handover brief: identical real withdrawal,
        # different tank temperature -> different fuel heating value and
        # different electricity.
        withdrawals = [r['entries']['gas']['withdrawal']['V']
                       for r in (a[0], b[0], c[0])]
        self.assertEqual(withdrawals, [2, 2, 2])
        self.assertEqual(a[0]['entries']['chp']['electric_mj'], 2)
        self.assertEqual(b[0]['entries']['chp']['electric_mj'], '5/2')
        self.assertEqual(c[0]['entries']['chp']['electric_mj'], '5/2')
        self.assertEqual(a[1]['entries']['chp']['electric_mj'], 2)

        plan = plan_for(('A', 2), ('B', 1), ('C', 1), quota=2)
        report = audit.batch_check(self.store, plan)

        self.assertTrue(report['ok'], report)
        self.assertEqual(report['principle'], audit.BATCH_PRINCIPLE)
        self.assertEqual(report['quota'], 2)
        self.assertEqual(report['computations'], 2)
        self.assertEqual(report['quota_remaining'], 0)
        self.assertEqual(report['handover_count'], 2)
        self.assertEqual(report['pending_count'], 1)
        # Content priority: the two-account warm signature is computed first
        # although A is the first list entry.
        self.assertEqual([g['members'] for g in report['groups']],
                         [['B', 'C'], ['A']])
        self.assertTrue(report['groups'][0]['shared'])
        self.assertEqual(report['groups'][0]['tick'], 1)
        self.assertFalse(report['groups'][1]['shared'])

        by = self.by_scene(report)
        self.assertEqual((by['B']['status'], by['B']['through'],
                          by['B']['handover'], by['B']['cutoff']),
                         ('handed_over', 1, True, 1))
        self.assertEqual((by['C']['status'], by['C']['through'],
                          by['C']['handover']), ('handed_over', 1, True))
        self.assertEqual((by['A']['status'], by['A']['through'],
                          by['A']['handover'], by['A']['next_tick']),
                         ('pending_quota', 1, False, 2))
        self.assertIsNone(by['A']['failure'])
        self.assertEqual([t['tick'] for t in by['A']['audited']], [1])
        self.assertEqual(by['B']['audited'][0]['group'], report['groups'][0]['id'])
        self.assertEqual(by['B']['audited'][0]['shared_with'], ['C'])
        self.assertEqual(by['C']['audited'][0]['shared_with'], ['B'])
        self.assertEqual(by['A']['audited'][0]['shared_with'], [])

        # The receipt carries the deterministic spend rationale.
        note = report['allocation_note']
        self.assertIn('g1', note)
        self.assertIn('B, C', note)
        self.assertIn('A 已核至第 1 拍', note)
        self.assertIn('第 2 拍因额度用尽标待核', note)
        # The report is plain JSON data for the CLI.
        self.assertEqual(json.loads(json.dumps(report)), report)

        # Shuffling the plan list must not change allocation.
        shuffled = audit.batch_check(
            self.store, plan_for(('C', 1), ('A', 2), ('B', 1), quota=2))
        self.assertEqual([g['members'] for g in shuffled['groups']],
                         [['B', 'C'], ['A']])
        self.assertEqual([row['scene'] for row in shuffled['scenes']],
                         ['C', 'A', 'B'])

        # The original single-scene audit path still works unchanged.
        self.assertTrue(audit.check(self.store, 'A')['ok'])
        self.assertTrue(audit.check(self.store, 'B')['ok'])

    def test_quota_zero_and_one_follow_content_priority_not_list_order(self):
        self.book('A', 2, temperature=0)
        self.book('B', 1)
        self.book('C', 1)
        items = [('A', 2), ('B', 1), ('C', 1)]

        one = audit.batch_check(self.store, plan_for(*items, quota=1))
        self.assertEqual(one['computations'], 1)
        self.assertEqual(one['groups'][0]['members'], ['B', 'C'])
        by = self.by_scene(one)
        self.assertTrue(by['B']['handover'] and by['C']['handover'])
        self.assertEqual(by['A']['status'], 'pending_quota')
        self.assertEqual((by['A']['through'], by['A']['next_tick']), (0, 1))

        zero = audit.batch_check(self.store, plan_for(*items, quota=0))
        self.assertEqual(zero['computations'], 0)
        self.assertEqual(zero['groups'], [])
        self.assertTrue(all(row['status'] == 'pending_quota'
                            and row['through'] == 0
                            and row['next_tick'] == 1
                            for row in zero['scenes']))

    def test_batch_is_read_only_against_the_ledger_view(self):
        self.book('A', 2, temperature=0)
        self.book('B', 1)
        before = self.ledger_dump()
        audit.batch_check(self.store, plan_for(('A', 2), ('B', 1), quota=2))
        self.assertEqual(self.ledger_dump(), before)

    # -- D/E: separate acid first ticks, state convergence at tick two ------

    def test_d_e_separate_first_ticks_and_shared_converged_second_tick(self):
        d = self.book('D', 2)
        e = self.book('E', 2, acid=1)

        # The first tick must be accounted separately: D acid decay is 0,
        # E's initial acid of 1 decays by 1.
        self.assertEqual(d[0]['entries']['feed']['acid_decay'], 0)
        self.assertEqual(e[0]['entries']['feed']['acid_decay'], 1)
        self.assertEqual(d[0]['entries']['gas']['withdrawal']['V'], 2)
        self.assertEqual(e[0]['entries']['gas']['withdrawal']['V'], 2)
        # Despite the different first-tick feed entry, business states
        # after tick 1 are identical, so tick 2 has one signature.
        self.assertEqual(d[0]['after'], e[0]['after'])

        report = audit.batch_check(
            self.store, plan_for(('D', 2), ('E', 2), quota=3))
        self.assertTrue(report['ok'], report)
        self.assertEqual(report['computations'], 3)
        self.assertEqual(report['handover_count'], 2)
        by = self.by_scene(report)
        self.assertTrue(by['D']['handover'] and by['E']['handover'])
        self.assertEqual((by['D']['through'], by['E']['through']), (2, 2))

        shape = [(g['tick'], g['members'], g['shared']) for g in report['groups']]
        self.assertEqual(shape,
                         [(1, ['D'], False), (1, ['E'], False),
                          (2, ['D', 'E'], True)])
        signatures = [g['signature'] for g in report['groups']]
        self.assertEqual(len(set(signatures)), 3)  # tick-1 signatures differ
        self.assertNotEqual(signatures[0], signatures[1])
        self.assertEqual(report['groups'][2]['members'], ['D', 'E'])

        self.assertEqual([t['tick'] for t in by['D']['audited']], [1, 2])
        self.assertEqual([t['tick'] for t in by['E']['audited']], [1, 2])
        self.assertEqual(by['D']['audited'][0]['shared_with'], [])
        self.assertEqual(by['E']['audited'][0]['shared_with'], [])
        self.assertEqual(by['D']['audited'][1]['shared_with'], ['E'])
        self.assertEqual(by['E']['audited'][1]['shared_with'], ['D'])

        # Both ledgers also pass the original full replay audit.
        self.assertTrue(audit.check(self.store, 'D')['ok'])
        self.assertTrue(audit.check(self.store, 'E')['ok'])

    # -- Shift copy with a rewritten raw packet number -----------------------

    def test_tampered_copy_e_stops_at_second_tick_raw_packet(self):
        self.book('D', 2)
        self.book('E', 2, acid=1)
        plan = plan_for(('D', 2), ('E', 2), quota=3)
        clean = audit.batch_check(self.store, plan)
        self.assertEqual(clean['handover_count'], 2)

        copy_path = Path(self.temp.name) / 'shift-copy.sqlite'
        shutil.copy2(self.path, copy_path)

        # In the handover copy, rewrite only E's tick-2 raw packet number
        # to D's packet number, then close and reopen the database.
        with Store(copy_path) as copy_store:
            with copy_store.transaction():
                row = copy_store.db.execute(
                    "SELECT data FROM raw_packet WHERE scene='E' AND tick=2 "
                    "AND kind='raw'").fetchone()
                data = json.loads(row['data'])
                self.assertEqual(data['id'], 'E:raw:2')
                data['id'] = 'D:raw:2'
                copy_store.db.execute(
                    'UPDATE raw_packet SET data=? WHERE scene=? AND tick=? '
                    'AND kind=?', (dump(data), 'E', 2, 'raw'))

        with Store(copy_path) as review:
            report = audit.batch_check(review, plan)
            by = self.by_scene(report)

            self.assertFalse(report['ok'])
            self.assertEqual(report['mismatch_count'], 1)
            self.assertEqual(report['computations'], 3)
            # D's correct account still hands over on the shared physics.
            self.assertTrue(by['D']['handover'])
            self.assertEqual(by['D']['through'], 2)
            self.assertIsNone(by['D']['failure'])
            # E is held at the tick-2 raw packet entry; only tick 1 is
            # verified range. D's correct result never signs E off.
            self.assertEqual(by['E']['status'], 'mismatch')
            self.assertFalse(by['E']['handover'])
            self.assertEqual(by['E']['through'], 1)
            self.assertEqual(by['E']['failure'],
                             {'tick': 2, 'field': 'ledger.raw.id'})
            self.assertEqual([t['tick'] for t in by['E']['audited']], [1])
            # The entry tamper does not prevent the physical sharing group.
            tick_two = [g for g in report['groups'] if g['tick'] == 2][0]
            self.assertEqual(tick_two['members'], ['D', 'E'])
            self.assertTrue(tick_two['shared'])

            # The unchanged legacy audit path pinpoints the same first field.
            e_check = audit.check(review, 'E')
            self.assertEqual((e_check['ok'], e_check['tick'], e_check['field']),
                             (False, 2, 'ledger.raw.id'))
            self.assertTrue(audit.check(review, 'D')['ok'])

        # The CLI batch entry reports the mismatch with exit code 4.
        plan_path = self.write_plan(plan, name='de-copy-plan.json')
        cli = self.invoke_cli('audit', '--batch', str(plan_path), db=copy_path)
        self.assertEqual(cli.returncode, 4, cli.stderr + cli.stdout)
        cli_report = json.loads(cli.stdout)
        self.assertEqual(cli_report['mismatch_count'], 1)
        cli_e = self.by_scene(cli_report)['E']
        self.assertEqual(cli_e['failure'], {'tick': 2, 'field': 'ledger.raw.id'})
        self.assertTrue(self.by_scene(cli_report)['D']['handover'])

    # -- Command entry and plan validation -----------------------------------

    def test_cli_batch_happy_path_legacy_audit_and_input_codes(self):
        self.book('D', 2)
        self.book('E', 2, acid=1)
        plan = plan_for(('D', 2), ('E', 2), quota=3)
        plan_path = self.write_plan(plan)

        result = self.invoke_cli('audit', '--batch', str(plan_path))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload['computations'], 3)
        self.assertEqual(payload['handover_count'], 2)
        # Receipt scene order follows the plan list; allocation does not.
        self.assertEqual([row['scene'] for row in payload['scenes']], ['D', 'E'])
        self.assertEqual([g['members'] for g in payload['groups']],
                         [['D'], ['E'], ['D', 'E']])

        # The original audit command without batch parameters still audits
        # every booked scene exactly as before.
        legacy = self.invoke_cli('audit')
        self.assertEqual(legacy.returncode, 0, legacy.stderr + legacy.stdout)
        self.assertTrue(json.loads(legacy.stdout)['ok'])

        bad_quota = self.write_plan({'quota': -1, 'items': []},
                                    name='bad-quota.json')
        bad = self.invoke_cli('audit', '--batch', str(bad_quota))
        self.assertEqual(bad.returncode, 2)
        self.assertIn('error', json.loads(bad.stdout))

        unknown_scene = self.write_plan(plan_for(('ghost', 0), quota=1),
                                         name='unknown-scene.json')
        missing = self.invoke_cli('audit', '--batch', str(unknown_scene))
        self.assertEqual(missing.returncode, 2)

        duplicate = self.write_plan(
            {'quota': 1, 'items': [{'scene': 'D'}, {'scene': 'D'}]},
            name='duplicate.json')
        dup = self.invoke_cli('audit', '--batch', str(duplicate))
        self.assertEqual(dup.returncode, 2)

    def test_batch_rejects_non_run_scene_and_bad_plan(self):
        self.store.load({'scene': 'gas-only', 'mode': 'gas'})
        with self.assertRaisesRegex(Rejected, 'batch_requires_run_mode'):
            audit.batch_check(self.store,
                              plan_for(('gas-only', 0), quota=1))
        with self.assertRaises(Rejected):
            audit.parse_batch_plan({'quota': 1})  # missing items
        with self.assertRaises(Rejected):
            audit.parse_batch_plan({'quota': True, 'items': []})  # bool quota
        with self.assertRaises(Rejected):
            audit.parse_batch_plan({'quota': 1, 'items': [{'scene': 'A',
                                                          'extra': 1}]})


if __name__ == '__main__':
    unittest.main()

"""Stdlib tests for the heat-table handoff workflow.

Covers the three source accounts from the task specification:
* the first account (G = 22/9, 73/9, 6, 0) whose naive min-deviation table
  3,8,6,0 flips tick 2 into a warm adjudication; the only valid handoff is
  2,9,6,0 and tick 2 stays cold;
* the 29 MJ account distinguishing the deviation (16,10,0,3 -> end T=1/2) and
  residual (16,9,0,4 -> end T=2/3) principles, the re-report branches
  (9 -> suffix 4; 10 -> suffix 3) after reopen, and post-handoff ticks 5-6
  raw gas outcomes (cold R=2 vs warm R=4);
* the 24 MJ rejection account where report 11 has a table completion but
  leaves the independent end tank at T=1 while the source ends below 1, so
  it is rejected at version 1 and report 12 settles the handoff;
plus feed/batch/acid reproduction from the acid fixture, a no-solution issue
that opens no scene, validation, persistence across reopen, shipped fixtures
and the CLI.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from digestion_loop import audit, heat_handoff as hh
from digestion_loop import fixtures, reactor
from digestion_loop.inputs import Rejected
from digestion_loop.store import Store

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Account builders (quantities as JSON/wire strings exactly like the spec)
# ---------------------------------------------------------------------------

def source_seed(scene, **extra):
    return {'scene': scene, 'mode': 'run', **extra}


def source_request(scene, tick, demand, aux=0, feed=None, key=None,
                   operation_id=None, **extra):
    request = {
        'scene': scene, 'tick': tick,
        'key': key or f'{scene}-src-key-{tick}',
        'operation_id': operation_id or f'{scene}-src-op-{tick}',
        'expected_version': tick - 1,
        'demand': demand,
    }
    if aux:
        request['aux'] = aux
    if feed is not None:
        request['feed'] = feed
    request.update(extra)
    return request


def bench_request(scene, tick, mj, *, feed=(), key=None, operation_id=None,
                  expected_version=None, heat_id=None):
    return {
        'scene': scene, 'tick': tick,
        'key': key or f'{scene}-key-{tick}',
        'operation_id': operation_id or f'{scene}-op-{tick}',
        'expected_version': tick - 1 if expected_version is None else expected_version,
        'feed': [{'batch': batch, 'kg': kg} for batch, kg in feed],
        'heat': {'id': heat_id or f'{scene}-heat-{tick}', 'mj': mj},
    }


def ex1_account():
    seed = source_seed('src-ex1', S=24, T='3/2', V=5, x='1/2', aux_stock=6)
    demands = [(1, 0), ('7/2', 0), ('3/2', 6), (3, 0)]
    requests = [source_request('src-ex1', t, demand, aux=aux)
                for t, (demand, aux) in enumerate(demands, 1)]
    return seed, requests


def ex2_account():
    seed = source_seed('src-ex2', S=24, T='7/4', V=3, x=1, aux_stock=6)
    demands = [(3, 6), (3, 0), (0, 0), (1, 0)]
    requests = [source_request('src-ex2', t, demand, aux=aux)
                for t, (demand, aux) in enumerate(demands, 1)]
    return seed, requests


def ex3_account():
    seed = source_seed('src-ex3', S=24, T='5/4', V=5, x='1/2', aux_stock=6)
    demands = [(3, 0), (2, 6), (1, 0), (4, 0)]
    requests = [source_request('src-ex3', t, demand, aux=aux)
                for t, (demand, aux) in enumerate(demands, 1)]
    return seed, requests


def no_solution_account():
    # T=1 opening, one tick delivering exact G=11/2: the total rule forces
    # reading 6, which leaves the independent tank at T=1 (warm) whereas the
    # source ends at 11/12 (cold).
    seed = source_seed('src-no', S=0, T=1, V=4, x=1, aux_stock=0)
    request = source_request('src-no', 1, '11/8')
    return seed, [request]


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'handoff.sqlite'
        self.store = Store(self.path, initialize=True)
        self.addCleanup(self.store.db.close)

    def reopen(self):
        self.store.db.close()
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        return self.store

    def run_source(self, seed, requests):
        self.store.load(seed)
        return [self.store.step('run', request) for request in requests]

    def issue(self, source, through, target, principle=hh.DEFAULT_PRINCIPLE,
              store=None):
        return hh.issue(store or self.store, source_scene=source, through=through,
                        target_scene=target, principle=principle)

    def drive(self, scene, readings, *, store=None, feeds=None, start=1):
        store = store or self.store
        receipts = []
        for offset, mj in enumerate(readings):
            tick = start + offset
            feed = (feeds or {}).get(tick, ())
            receipts.append(store.step(
                'reactor', bench_request(scene, tick, mj, feed=feed)))
        return receipts


# ---------------------------------------------------------------------------
# Pure planner: every numeric verdict from the specification
# ---------------------------------------------------------------------------

class PlannerNumbers(unittest.TestCase):
    @staticmethod
    def spec(Gs, T0, warm, end_warm):
        from fractions import Fraction
        return {'T0': Fraction(T0), 'end_warm': end_warm,
                'ticks': [{'G': Fraction(g), 'warm': warm[i]}
                          for i, g in enumerate(Gs)]}

    def test_round_half_up(self):
        from fractions import Fraction
        self.assertEqual(hh.round_half_up(Fraction(149, 9)), 17)
        self.assertEqual(hh.round_half_up(Fraction(1422, 49)), 29)
        self.assertEqual(hh.round_half_up(Fraction(512, 21)), 24)
        self.assertEqual(hh.round_half_up(Fraction(11, 2)), 6)
        self.assertEqual(hh.round_half_up(Fraction(5, 2)), 3)

    def test_example1_only_2_9_6_0_is_thermally_feasible(self):
        from fractions import Fraction
        spec = self.spec(['22/9', '73/9', 6, 0], '3/2',
                         [True, False, True, True], False)
        plans = hh.enumerate_plans(spec)
        self.assertEqual([p['readings'] for p in plans], [[2, 9, 6, 0]])
        chosen = hh.select_plan(plans, 'deviation')
        self.assertEqual(chosen['readings'], [2, 9, 6, 0])
        self.assertEqual(chosen['deviation_mj'], Fraction(4, 3))
        # The naive min-deviation table (3,8,6,0) flips tick 2 to warm:
        starts, end_k = hh.thermal_starts(Fraction(3, 2), [3, 8, 6, 0])
        self.assertTrue(starts[1], 'naive table adjudicates tick 2 warm')
        starts, end_k = hh.thermal_starts(Fraction(3, 2), [2, 9, 6, 0])
        self.assertEqual(starts, [True, False, True, True])
        self.assertEqual(end_k / 6, Fraction(1, 3))

    def test_example2_two_principles_and_dynamic_suffixes(self):
        from fractions import Fraction
        spec = self.spec(['114/7', '468/49', 0, '156/49'], '7/4',
                         [True, True, True, True], False)
        plans = hh.enumerate_plans(spec)
        self.assertEqual({tuple(p['readings']) for p in plans},
                         {(16, 10, 0, 3), (17, 9, 0, 3), (16, 9, 0, 4)})
        dev = hh.select_plan(plans, 'deviation')
        res = hh.select_plan(plans, 'residual')
        self.assertEqual(dev['readings'], [16, 10, 0, 3])
        self.assertEqual(dev['deviation_mj'], Fraction(45, 49))
        self.assertEqual(dev['end_T'], Fraction(1, 2))
        self.assertEqual(res['readings'], [16, 9, 0, 4])
        self.assertEqual(res['end_K'], 4)
        self.assertEqual(res['end_T'], Fraction(2, 3))
        # After actual prefix 16 + report 9 the suffix is forced to 0,4.
        p9 = hh.enumerate_plans(spec, (16, 9))
        self.assertEqual([p['readings'] for p in p9], [[16, 9, 0, 4]])
        # After 16 + report 10 the suffix is forced to 0,3.
        p10 = hh.enumerate_plans(spec, (16, 10))
        self.assertEqual([p['readings'] for p in p10], [[16, 10, 0, 3]])

    def test_example2_post_handoff_ticks_five_and_six(self):
        # Route deviation ends at T=1/2: tick 5 gets 8 MJ, tick 6 starts cold.
        _, k5_cold = hh.thermal_starts(Fraction(1, 2), [8])
        state_cold = {'S': 24, 'A': 0, 'D': 0, 'T': k5_cold / 6,
                      'feed_state': 'open', 'heat_source': None}
        _, entry_cold, raw_cold = reactor.convert(
            state_cold, {}, {'scene': 'x', 'tick': 6, 'feed': []})
        self.assertFalse(entry_cold['warm'])
        self.assertEqual((raw_cold['V'], raw_cold['x']), (2, Fraction(1, 2)))
        # Route residual ends at T=2/3: tick 5 leaves K=6 -> tick 6 warm.
        _, k5_warm = hh.thermal_starts(Fraction(2, 3), [8])
        state_warm = {'S': 24, 'A': 0, 'D': 0, 'T': k5_warm / 6,
                      'feed_state': 'open', 'heat_source': None}
        _, entry_warm, raw_warm = reactor.convert(
            state_warm, {}, {'scene': 'x', 'tick': 6, 'feed': []})
        self.assertTrue(entry_warm['warm'])
        self.assertEqual((raw_warm['V'], raw_warm['x']), (4, Fraction(3, 4)))

    def test_example3_report_11_has_table_completion_but_no_thermal_finish(self):
        from fractions import Fraction
        spec = self.spec(['22/3', '242/21', '58/21', '58/21'], '5/4',
                         [True, True, True, True], False)
        bad = hh.enumerate_plans(spec, (7, 11), thermal=True)
        self.assertEqual(bad, [])
        table_only = hh.enumerate_plans(spec, (7, 11), thermal=False)
        self.assertEqual([p['readings'] for p in table_only], [[7, 11, 3, 3]])
        starts, end_k = hh.thermal_starts(Fraction(5, 4), [7, 11, 3, 3])
        self.assertEqual(starts, [True, True, True, True])
        self.assertEqual(end_k / 6, 1)  # independent end T stays exactly 1
        good = hh.enumerate_plans(spec, (7, 12))
        self.assertEqual({tuple(p['readings']) for p in good},
                         {(7, 12, 2, 3), (7, 12, 3, 2)})
        chosen = hh.select_plan(hh.enumerate_plans(spec), 'deviation')
        self.assertEqual(chosen['readings'], [7, 12, 2, 3])


# ---------------------------------------------------------------------------
# End-to-end ledger flows
# ---------------------------------------------------------------------------

class Example1Flow(StoreCase):
    def test_signature_issued_table_reproduces_cold_second_tick(self):
        seed, requests = ex1_account()
        receipts = self.run_source(seed, requests)
        self.assertEqual([r['entries']['heat']['G'] for r in receipts],
                         ['22/9', '73/9', 6, 0])
        view = self.issue('src-ex1', 4, 'bench-ex1')
        self.assertEqual(view['principle'], 'deviation')
        self.assertEqual(view['principle_basis'], 'sum_abs_deviation_mj')
        self.assertEqual(view['issued_plan']['readings'], [2, 9, 6, 0])
        self.assertEqual(view['issued_plan']['sum_abs_deviation_mj'], '4/3')
        self.assertEqual([tick['G'] for tick in view['table']],
                         ['22/9', '73/9', 6, 0])
        self.assertEqual([tick['choices'] for tick in view['table']],
                         [[2, 3], [8, 9], [6], [0]])
        self.assertEqual(view['feasible_completions'], 1)

        bench = self.drive('bench-ex1', [2, 9, 6, 0])
        expected_raw = [(4, '3/4', True), (2, '1/2', False),
                        (4, '3/4', True), (4, '3/4', True)]
        for tick, (receipt, src, (volume, ratio, warm)) in enumerate(
                zip(bench, receipts, expected_raw), 1):
            raw = receipt['entries']['raw']
            self.assertEqual((raw['V'], raw['x'], receipt['entries']['feed']['warm']),
                             (volume, ratio, warm), tick)
            self.assertEqual((raw['V'], raw['x']),
                             (src['entries']['raw']['V'], src['entries']['raw']['x']),
                             tick)
        self.assertEqual([r['after']['reactor']['T'] for r in bench],
                         ['5/6', '4/3', '4/3', '1/3'])
        self.assertEqual([r['entries']['heat']['dissipated'] for r in bench],
                         [6, 6, 6, 6])

        reopened = self.reopen()
        again = hh.view(reopened, 'bench-ex1')
        self.assertEqual(again['status'], 'complete')
        self.assertEqual(again['version'], 4)
        self.assertEqual([item['mj'] for item in again['actual']], [2, 9, 6, 0])
        self.assertEqual(again['recommendation']['pending'], [])
        self.assertTrue(audit.check(reopened, 'bench-ex1')['ok'])
        self.assertTrue(audit.check(reopened, 'src-ex1')['ok'])
        source_tick2 = reopened.show('run', 'src-ex1', 2)
        self.assertEqual(source_tick2['receipt']['entries']['heat']['G'], '73/9')
        self.assertEqual(source_tick2['receipt']['entries']['raw']['x'], '1/2')
        self.assertEqual(reopened.show('run', 'src-ex1', 4)['receipt'], receipts[3])


class Example2Routes(StoreCase):
    def setUp(self):
        super().setUp()
        seed, requests = ex2_account()
        self.source_receipts = self.run_source(seed, requests)
        self.assertEqual([r['entries']['heat']['G'] for r in self.source_receipts],
                         ['114/7', '468/49', 0, '156/49'])

    def test_both_principles_issue_and_continue_after_handoff(self):
        dev_view = self.issue('src-ex2', 4, 'bench-dev', 'deviation')
        res_view = self.issue('src-ex2', 4, 'bench-res', 'residual')
        self.assertEqual(dev_view['issued_plan']['readings'], [16, 10, 0, 3])
        self.assertEqual(dev_view['issued_plan']['end_temperature'], '1/2')
        self.assertEqual(res_view['issued_plan']['readings'], [16, 9, 0, 4])
        self.assertEqual(res_view['issued_plan']['end_temperature'], '2/3')
        self.assertEqual(res_view['issued_plan']['residual_heat_mj'], 4)

        dev = self.drive('bench-dev', [16, 10, 0, 3])
        res = self.drive('bench-res', [16, 9, 0, 4])
        self.assertEqual(dev[-1]['after']['reactor']['T'], '1/2')
        self.assertEqual(res[-1]['after']['reactor']['T'], '2/3')
        # Post-handoff ordinary independent steps: tick 5 gets 8 MJ, tick 6
        # gets no heat; neither tick feeds.
        dev5 = self.store.step('reactor', bench_request('bench-dev', 5, 8))
        dev6 = self.store.step('reactor', bench_request('bench-dev', 6, 0))
        self.assertEqual(dev5['after']['reactor']['T'], '5/6')
        self.assertEqual((dev6['entries']['raw']['V'], dev6['entries']['raw']['x']),
                         (2, '1/2'))
        res5 = self.store.step('reactor', bench_request('bench-res', 5, 8))
        res6 = self.store.step('reactor', bench_request('bench-res', 6, 0))
        self.assertEqual(res5['after']['reactor']['T'], 1)
        self.assertEqual((res6['entries']['raw']['V'], res6['entries']['raw']['x']),
                         (4, '3/4'))
        # The gate no longer governs ticks past the cutoff.
        self.assertEqual(hh.view(self.store, 'bench-dev')['status'], 'complete')
        self.assertTrue(audit.check(self.store, 'bench-dev')['ok'])
        self.assertTrue(audit.check(self.store, 'bench-res')['ok'])

    def test_reopen_and_report_9_redirects_tick_four_to_4(self):
        view = self.issue('src-ex2', 4, 'dyn-9')
        self.assertEqual(view['issued_plan']['readings'], [16, 10, 0, 3])
        first = self.store.step('reactor', bench_request('dyn-9', 1, 16))
        self.assertEqual(first['after']['reactor']['T'], 2)
        reopened = self.reopen()
        second = reopened.step('reactor', bench_request(
            'dyn-9', 2, 9, key='dyn-9-k2', operation_id='dyn-9-o2'))
        self.assertEqual(second['entries']['heat']['G'], 9)
        query = hh.view(reopened, 'dyn-9')
        self.assertEqual([item['mj'] for item in query['actual']], [16, 9])
        self.assertEqual([item['mj'] for item in query['recommendation']['pending']],
                         [0, 4])
        self.drive('dyn-9', [0, 4], store=reopened, start=3)
        final = hh.view(reopened, 'dyn-9')
        self.assertEqual(final['status'], 'complete')
        self.assertEqual([item['mj'] for item in final['actual']], [16, 9, 0, 4])
        sixth = self._continue_to_sixth(reopened, 'dyn-9')
        self.assertEqual((sixth['entries']['raw']['V'], sixth['entries']['raw']['x']),
                         (4, '3/4'))
        self.assertEqual(reopened.show('reactor', 'dyn-9', 1)['receipt']['entries']['heat']['G'], 16)

    def test_reopen_and_report_10_keeps_tick_four_at_3(self):
        self.issue('src-ex2', 4, 'dyn-10')
        self.store.step('reactor', bench_request('dyn-10', 1, 16))
        reopened = self.reopen()
        reopened.step('reactor', bench_request(
            'dyn-10', 2, 10, key='dyn-10-k2', operation_id='dyn-10-o2'))
        query = hh.view(reopened, 'dyn-10')
        self.assertEqual([item['mj'] for item in query['recommendation']['pending']],
                         [0, 3])
        self.drive('dyn-10', [0, 3], store=reopened, start=3)
        sixth = self._continue_to_sixth(reopened, 'dyn-10')
        self.assertEqual((sixth['entries']['raw']['V'], sixth['entries']['raw']['x']),
                         (2, '1/2'))
        self.assertEqual(hh.view(reopened, 'dyn-10')['issued_plan']['readings'],
                         [16, 10, 0, 3])

    @staticmethod
    def _continue_to_sixth(store, scene):
        store.step('reactor', bench_request(scene, 5, 8))
        return store.step('reactor', bench_request(scene, 6, 0))


class Example3Rejection(StoreCase):
    def test_report_11_rejected_at_version_1_then_12_settles(self):
        seed, requests = ex3_account()
        receipts = self.run_source(seed, requests)
        self.assertEqual([r['entries']['heat']['G'] for r in receipts],
                         ['22/3', '242/21', '58/21', '58/21'])
        view = self.issue('src-ex3', 4, 'rej3')
        self.assertEqual(view['issued_plan']['readings'], [7, 12, 2, 3])
        self.drive('rej3', [7])

        reopened = self.reopen()
        # Out-of-range and non-integer reports are rejected before any write.
        with self.assertRaisesRegex(Rejected, 'handoff_reading_not_adjacent'):
            reopened.step('reactor', bench_request('rej3', 2, 10,
                                                   key='bad-range', operation_id='bad-range-op'))
        with self.assertRaisesRegex(Rejected, 'handoff_reading_not_integer'):
            reopened.step('reactor', bench_request('rej3', 2, '11.5',
                                                   key='bad-frac', operation_id='bad-frac-op'))
        # The adjacent, drift-legal 11 has a table completion but cannot end
        # cold on the independent tank: reject and keep version 1.
        with self.assertRaisesRegex(Rejected, 'handoff_no_completion:thermal_adjudication'):
            reopened.step('reactor', bench_request('rej3', 2, 11,
                                                   key='bad-11', operation_id='bad-11-op'))
        state = reopened.show('reactor', 'rej3')
        self.assertEqual(state['version'], 1)
        self.assertEqual(reopened.db.execute(
            'SELECT COUNT(*) FROM event WHERE scene=? AND tick=2', ('rej3',)).fetchone()[0], 0)
        self.assertEqual(reopened.db.execute(
            "SELECT COUNT(*) FROM heat_entry WHERE scene=? AND tick=2", ('rej3',)).fetchone()[0], 0)
        self.assertIsNone(reopened.db.execute(
            'SELECT 1 FROM event WHERE operation_id=?', ('bad-11-op',)).fetchone())
        query = hh.view(reopened, 'rej3')
        self.assertEqual(query['status'], 'active')
        self.assertEqual(query['version'], 1)
        self.assertEqual([item['mj'] for item in query['actual']], [7])
        self.assertEqual([item['mj'] for item in query['recommendation']['pending']],
                         [12, 2, 3])

        accepted = reopened.step('reactor', bench_request(
            'rej3', 2, 12, key='good-12', operation_id='good-12-op'))
        self.assertEqual(accepted['entries']['heat']['G'], 12)
        query = hh.view(reopened, 'rej3')
        self.assertEqual([item['mj'] for item in query['recommendation']['pending']], [2, 3])
        self.drive('rej3', [2, 3], store=reopened, start=3)

        final = reopened.show('reactor', 'rej3')
        self.assertEqual(final['version'], 4)
        self.assertEqual(final['state']['reactor']['T'], '5/6')
        bench_receipts = [reopened.show('reactor', 'rej3', tick)['receipt']
                          for tick in range(1, 5)]
        for receipt, source in zip(bench_receipts, receipts):
            self.assertEqual((receipt['entries']['raw']['V'], receipt['entries']['raw']['x']),
                             (source['entries']['raw']['V'], source['entries']['raw']['x']))
            self.assertEqual(receipt['entries']['feed']['warm'], True)
        self.assertEqual(hh.view(reopened, 'rej3')['status'], 'complete')
        self.assertTrue(audit.check(reopened, 'rej3')['ok'])
        self.assertTrue(audit.check(reopened, 'src-ex3')['ok'])
        source_end = reopened.show('run', 'src-ex3', 4)
        self.assertEqual(source_end['state']['reactor']['T'], '58/63')
        self.assertEqual(source_end['receipt']['entries']['heat']['G'], '58/21')
        self.assertEqual(reopened.show('run', 'src-ex3', 2)['receipt']['entries']['heat']['G'],
                         '242/21')


class NoSolutionAndValidation(StoreCase):
    def test_no_feasible_plan_opens_no_scene(self):
        seed, requests = no_solution_account()
        self.run_source(seed, requests)
        with self.assertRaisesRegex(Rejected, 'handoff_no_feasible_plan:thermal_adjudication'):
            hh.issue(self.store, source_scene='src-no', through=1, target_scene='ghost')
        self.assertIsNone(self.store.db.execute(
            'SELECT 1 FROM scenario WHERE scene=?', ('ghost',)).fetchone())
        self.assertIsNone(self.store.db.execute(
            'SELECT 1 FROM handoff WHERE scene=?', ('ghost',)).fetchone())
        self.assertTrue(audit.check(self.store, 'src-no')['ok'])

    def test_issue_parameter_and_source_validation(self):
        seed, requests = ex1_account()
        self.run_source(seed, requests)
        with self.assertRaisesRegex(Rejected, 'invalid_handoff_principle'):
            self.issue('src-ex1', 4, 'bad-principle', principle='clever')
        with self.assertRaisesRegex(Rejected, 'handoff_through_range'):
            self.issue('src-ex1', 0, 'bad-through-0')
        with self.assertRaisesRegex(Rejected, 'handoff_through_range'):
            self.issue('src-ex1', 25, 'bad-through-25')
        with self.assertRaisesRegex(Rejected, 'handoff_source_cutoff_not_sealed'):
            self.issue('src-ex1', 5, 'beyond-cutoff')
        self.store.load({'scene': 'plain-reactor', 'mode': 'reactor', 'T': 1})
        with self.assertRaisesRegex(Rejected, 'handoff_source_must_be_run'):
            self.issue('plain-reactor', 1, 'from-reactor')
        with self.assertRaisesRegex(Rejected, 'unknown_handoff'):
            hh.view(self.store, 'missing-handoff')

    def test_feed_mismatch_and_ordinary_steps_still_work(self):
        seed, requests = ex1_account()
        self.run_source(seed, requests)
        self.issue('src-ex1', 4, 'bench-feed')
        with self.assertRaisesRegex(Rejected, 'handoff_feed_mismatch'):
            self.store.step('reactor', bench_request(
                'bench-feed', 1, 2, feed=[('不存在', 1)], key='feed-bad',
                operation_id='feed-bad-op'))
        self.assertEqual(self.store.show('reactor', 'bench-feed')['version'], 0)
        # A reactor scene without any handoff is the ordinary independent drill.
        self.store.load({'scene': 'ordinary', 'mode': 'reactor', 'T': 1})
        receipt = self.store.step('reactor', bench_request(
            'ordinary', 1, 6, key='ordinary-1', operation_id='ordinary-op-1'))
        self.assertEqual(receipt['entries']['heat']['G'], 6)
        self.assertEqual(receipt['entries']['feed']['warm'], True)


class AcidFeedReproduction(StoreCase):
    def test_fixture_feeds_batches_acid_and_raw_are_reproduced(self):
        example = fixtures.fixture('acid')
        source_receipts = self.run_source(example['seed'], example['requests'])
        view = self.issue('acid', 4, 'acid-bench')
        self.assertEqual(view['issued_plan']['readings'], [12, 6, 0, 12])
        for tick, source_request in enumerate(example['requests'], 1):
            feed = [(line['batch'], line['kg']) for line in source_request.get('feed', [])]
            receipt = self.store.step('reactor', bench_request(
                'acid-bench', tick, view['issued_plan']['readings'][tick - 1],
                feed=feed, key=f'acid-bench-k{tick}', operation_id=f'acid-bench-op{tick}'))
            source = source_receipts[tick - 1]
            self.assertEqual(receipt['entries']['feed']['reasons'],
                             source['entries']['feed']['reasons'])
            self.assertEqual(
                [(line['batch'], line['debit_kg'], line['after_kg'])
                 for line in receipt['entries']['feed']['lines']],
                [(line['batch'], line['debit_kg'], line['after_kg'])
                 for line in source['entries']['feed']['lines']])
            self.assertEqual((receipt['entries']['raw']['V'], receipt['entries']['raw']['x']),
                             (source['entries']['raw']['V'], source['entries']['raw']['x']))
            for key in ('S', 'A', 'D', 'feed_state'):
                self.assertEqual(receipt['after']['reactor'][key],
                                 source['after']['reactor'][key], (tick, key))
            self.assertEqual(receipt['after']['batches'], source['after']['batches'])
        self.assertTrue(audit.check(self.store, 'acid-bench')['ok'])
        self.assertTrue(audit.check(self.store, 'acid')['ok'])
        # The source ledger and its original receipts remain fully queryable.
        reopened = self.reopen()
        for tick in range(1, 5):
            shown = reopened.show('run', 'acid', tick)
            self.assertEqual(shown['receipt'], source_receipts[tick - 1])


class HandoffCli(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.db = self.work / 'cli.sqlite'

    def invoke(self, *args, expected=0):
        argv = [sys.executable, '-B', '-m', 'digestion_loop', '--db', str(self.db), *args]
        result = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, expected,
                         f'args={args}\nstdout={result.stdout}\nstderr={result.stderr}')
        return json.loads(result.stdout) if result.stdout.strip() else None

    def write_json(self, name, payload):
        path = self.work / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_cli_full_reject_and_settle_flow(self):
        seed, requests = ex3_account()
        seed_path = self.write_json('src3-seed.json', seed)
        self.invoke('init', '--file', str(seed_path))
        for tick, request in enumerate(requests, 1):
            path = self.write_json(f'src3-req-{tick}.json', request)
            receipt = self.invoke('run', 'step', '--file', str(path))
            self.assertEqual(receipt['tick'], tick)
        issued = self.invoke('handoff', 'issue', '--source', 'src-ex3',
                             '--through', '4', '--scene', 'cli-rej3')
        self.assertEqual(issued['issued_plan']['readings'], [7, 12, 2, 3])

        t1 = self.invoke('handoff', 'request', 'cli-rej3', '1', '--mj', '7',
                         '--out', str(self.work / 'bench-t1.json'))
        self.assertEqual(t1['request']['heat']['mj'], 7)
        self.invoke('reactor', 'step', '--file', str(self.work / 'bench-t1.json'))

        bad = self.invoke('handoff', 'request', 'cli-rej3', '2', '--mj', '11',
                           '--key', 'cli-bad-11', '--operation-id', 'cli-bad-11-op',
                           '--out', str(self.work / 'bench-t2-bad.json'))
        self.assertEqual(bad['request']['expected_version'], 1)
        failed = self.invoke('reactor', 'step', '--file',
                             str(self.work / 'bench-t2-bad.json'), expected=2)
        self.assertEqual(failed['error'], 'handoff_no_completion:thermal_adjudication:'
                                         'table_completions=1')

        query = self.invoke('handoff', 'show', 'cli-rej3')
        self.assertEqual(query['status'], 'active')
        self.assertEqual(query['version'], 1)
        self.assertEqual([item['mj'] for item in query['actual']], [7])

        self.invoke('handoff', 'request', 'cli-rej3', '2', '--mj', '12',
                    '--out', str(self.work / 'bench-t2.json'))
        self.invoke('reactor', 'step', '--file', str(self.work / 'bench-t2.json'))
        self.invoke('handoff', 'request', 'cli-rej3', '3',
                    '--out', str(self.work / 'bench-t3.json'))
        self.invoke('reactor', 'step', '--file', str(self.work / 'bench-t3.json'))
        self.invoke('handoff', 'request', 'cli-rej3', '4',
                    '--out', str(self.work / 'bench-t4.json'))
        self.invoke('reactor', 'step', '--file', str(self.work / 'bench-t4.json'))

        done = self.invoke('handoff', 'show', 'cli-rej3')
        self.assertEqual(done['status'], 'complete')
        self.assertEqual(done['version'], 4)
        bench_show = self.invoke('reactor', 'show', 'cli-rej3')
        self.assertEqual(bench_show['state']['reactor']['T'], '5/6')
        source_t2 = self.invoke('run', 'show', 'src-ex3', '--version', '2')
        self.assertEqual(source_t2['receipt']['entries']['heat']['G'], '242/21')
        listings = self.invoke('handoff', 'list')
        self.assertTrue(any(item['handoff'] == 'cli-rej3' for item in listings['handoffs']))
        audit_result = self.invoke('audit')
        self.assertTrue(audit_result['ok'], audit_result)

    def test_cli_principle_choice_for_example2(self):
        seed, requests = ex2_account()
        seed_path = self.write_json('src2-seed.json', seed)
        self.invoke('init', '--file', str(seed_path))
        for tick, request in enumerate(requests, 1):
            path = self.write_json(f'src2-req-{tick}.json', request)
            self.invoke('run', 'step', '--file', str(path))
        dev = self.invoke('handoff', 'issue', '--source', 'src-ex2', '--through', '4',
                          '--scene', 'cli-dev', '--principle', 'deviation')
        res = self.invoke('handoff', 'issue', '--source', 'src-ex2', '--through', '4',
                          '--scene', 'cli-res', '--principle', 'residual')
        self.assertEqual(dev['issued_plan']['readings'], [16, 10, 0, 3])
        self.assertEqual(res['issued_plan']['readings'], [16, 9, 0, 4])
        # Re-issuing the identical handoff is idempotent.
        again = self.invoke('handoff', 'issue', '--source', 'src-ex2', '--through', '4',
                             '--scene', 'cli-dev', '--principle', 'deviation')
        self.assertEqual(again['issued_plan']['readings'], [16, 10, 0, 3])
        self.invoke('handoff', 'issue', '--source', 'src-ex2', '--through', '4',
                    '--scene', 'cli-dev', '--principle', 'residual', expected=2)


class ShippedHandoffFixtures(StoreCase):
    """The JSON fixtures shipped for the runbook must reproduce the spec numbers."""

    def check_fixture(self, name, expected_g, expected_plans):
        example = fixtures.fixture(name)
        receipts = self.run_source(example['seed'], example['requests'])
        self.assertEqual([r['entries']['heat']['G'] for r in receipts], expected_g)
        source = example['seed']['scene']
        for principle, readings in expected_plans.items():
            target = f'{name}-{principle}'
            view = self.issue(source, len(example['requests']), target, principle)
            self.assertEqual(view['issued_plan']['readings'], readings,
                             (name, principle))

    def test_cold_turn_fixture(self):
        self.check_fixture(
            'handoff-cold-turn', ['22/9', '73/9', 6, 0],
            {'deviation': [2, 9, 6, 0], 'residual': [2, 9, 6, 0]})

    def test_two_routes_fixture(self):
        self.check_fixture(
            'handoff-two-routes', ['114/7', '468/49', 0, '156/49'],
            {'deviation': [16, 10, 0, 3], 'residual': [16, 9, 0, 4]})

    def test_reject_fixture_issues_settleable_table(self):
        self.check_fixture(
            'handoff-reject', ['22/3', '242/21', '58/21', '58/21'],
            {'deviation': [7, 12, 2, 3], 'residual': [7, 12, 2, 3]})


if __name__ == '__main__':
    unittest.main(verbosity=2)

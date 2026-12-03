from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

import digestion_loop
from digestion_loop import audit, fixtures
from digestion_loop.inputs import Rejected, quantity, read
from digestion_loop.store import Store


def command(scene, tick=1, **actions):
    return dict(scene=scene, tick=tick, operation_id=f'op-{tick}', key=f'key-{tick}',
                expected_version=tick - 1, **actions)


class Baseline(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'baseline.sqlite'
        self.store = self.open(initialize=True)

    def open(self, **options):
        store = Store(self.path, **options)
        self.addCleanup(store.db.close)
        return store

    def route(self, name, through=None):
        example = fixtures.fixture(name)
        self.store.load(example['seed'])
        return [self.store.step(example['seed']['mode'], item)
                for item in example['requests'][:through]]

    def persisted(self, mode, name, receipt):
        with Store(self.path) as reopened:
            self.assertEqual(reopened.show(mode, name)['state'], receipt['after'])
            self.assertEqual(reopened.show(mode, name)['receipt'], receipt)
            self.assertTrue(audit.check(reopened, name)['ok'])

    def assert_fields(self, value, **expected):
        self.assertEqual({key: value[key] for key in expected}, expected)

    def test_acid_lag_atomic_refusal_and_unlock(self):
        first, locked, held, recovered = self.route('acid')
        self.assert_fields(first['entries']['feed'], actual={'kg': 8, 'L': 6, 'Q': 6},
                           residual_kg=2, R=4)
        self.assert_fields(first['after']['reactor'], A=0, S=2, D=6, T=2)
        self.assert_fields(first['entries']['chp'], b=4, return_mj=12)
        self.assert_fields(locked['entries']['feed'], reasons=['acid_locked'], R=2, acid_decay=2)
        self.assert_fields(locked['after']['reactor'], A=4, S=0, D=0, T=2)
        self.assert_fields(locked['entries']['chp'], b=2, return_mj=6)
        self.assertEqual(locked['after']['batches']['丙']['kg'], 4)
        self.assert_fields(held['after']['reactor'], A=2, T=1, feed_state='acid_locked')
        self.assert_fields(held['entries']['raw'], x=None, V=0)
        self.assert_fields(held['entries']['chp'], b=0, return_mj=0)
        self.assert_fields(recovered['after']['reactor'], A=0, T=2, feed_state='open')
        self.assert_fields(recovered['entries']['raw'], V=4, x='3/4')
        self.assertEqual(recovered['entries']['chp']['b'], 4)
        self.assertEqual(recovered['after']['batches']['丙']['kg'], 0)
        self.assertEqual(recovered['entries']['replace_filter']['retired'], 2)
        self.assertEqual(recovered['entries']['replace_dryer']['retired'], 12)
        _, control = self.route('acid-control')
        self.assert_fields(control['after']['reactor'], A=0, S=2)
        self.assert_fields(control['entries']['feed'], actual={'kg': 4, 'L': 4, 'Q': 0}, R=4)
        self.assert_fields(control['entries']['chp'], b=4, return_mj=12)
        self.persisted('run', 'acid', recovered)
        self.persisted('run', 'acid-control', control)

    def test_media_exact_exhaustion_bypass_vent_and_stale_replacement(self):
        first, failed, recovered = self.route('media')
        gas = first['entries']['gas']
        self.assert_fields(gas['vent'], V=2, M='3/2', C='1/2')
        self.assert_fields(first['after']['holder'], V=2, pressure=104)
        self.assert_fields(first['after']['media']['filter'], balance=0, status='depleted')
        self.assert_fields(first['entries']['chp'], b=4, return_mj=12)
        gas = failed['entries']['gas']
        self.assert_fields(gas, B=0, captured={'sulfur': 0, 'moisture': 8})
        self.assert_fields(gas['bypass'], V=4, M=3, C=1, sulfur=4, moisture=0)
        self.assertEqual(failed['after']['media']['dryer']['balance'], 8)
        self.assertEqual(failed['entries']['chp']['electric_kwh'], 0)
        self.assertEqual(failed['after']['reactor']['T'], 1)
        self.assert_fields(recovered['entries']['chp'], b=4, return_mj=12)
        self.assertEqual(recovered['after']['reactor']['T'], 2)
        _, control = self.route('media-control')
        self.assertEqual(control['entries']['gas']['bypass']['V'], 0)
        self.assert_fields(control['entries']['chp'], b=4, return_mj=12)
        self.assertEqual(control['after']['reactor']['T'], 2)
        with self.assertRaisesRegex(Rejected, 'stale_generation:filter'):
            self.store.step('run', command('media', 4, replace_filter=1, replace_dryer=1))
        self.persisted('run', 'media', recovered)
        self.persisted('run', 'media-control', control)

    def test_thermal_trip_reset_rollback_and_cold_fuel(self):
        first, second = self.route('thermal', 2)
        self.assert_fields(first['entries']['chp'], b=0, reasons=['tripped'])
        self.assert_fields(first['entries']['heat'], gap=6, T1=0)
        self.assertEqual(first['after']['holder']['V'], 6)
        self.assert_equal_thermal_second(second)
        normal, normal_second = self.route('thermal-control')
        self.assert_fields(normal['entries']['chp'], b=4, fuel_mj=24, electric_kwh='5/3', return_mj=12)
        self.assertEqual(normal['after']['reactor']['T'], 2)
        self.assertEqual(normal_second['entries']['raw']['V'], 4)
        self.persisted('run', 'thermal-control', normal_second)
        self.store.db.close()
        requests = fixtures.fixture('thermal')['requests']

        def interrupt():
            # Observe pending writes from the failing connection before raising.
            self.assertEqual(failing.db.execute('SELECT COUNT(*) FROM gas_entry WHERE tick=3').fetchone()[0], 1)
            self.assertEqual(failing.db.execute('SELECT COUNT(*) FROM energy_entry WHERE tick=3').fetchone()[0], 0)
            raise sqlite3.OperationalError('injected write interruption')

        with Store(self.path, after_gas=interrupt) as failing:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'interruption'):
                failing.step('run', requests[2])
        self.persisted('run', 'thermal', second)
        with Store(self.path) as reopened:
            self.assertIsNone(reopened.db.execute('SELECT 1 FROM event WHERE scene=? AND tick=3',
                                                  ('thermal',)).fetchone())
            self.assertEqual(reopened.ledger('thermal', 3), {})
            third = reopened.step('run', requests[2])
            self.assertEqual(reopened.step('run', requests[2]), third)
            self.assert_fields(third['entries']['gas'], x='19/32')
            self.assert_fields(third['entries']['chp'], b=2, return_mj='19/4')
            self.assert_fields(third['entries']['aux'], used=6, after=0)
            self.assertEqual(third['after']['reactor']['T'], '13/8')
            self.assertEqual(third['after']['media']['filter']['balance'], 0)
            fourth = reopened.step('run', requests[3])
            self.assert_fields(fourth['entries']['raw'], V=4, x='3/4', heat_source={'tick': 3, 'entries': ['chp', 'aux']})
            self.assertEqual(reopened.step('run', requests[2]), third)
        self.persisted('run', 'thermal', fourth)

    def assert_equal_thermal_second(self, second):
        self.assert_fields(second['entries']['raw'], V=2, x='1/2')
        self.assert_fields(second['entries']['gas'], x='11/16')
        self.assertEqual(second['entries']['gas']['vent']['V'], 2)
        self.assert_fields(second['entries']['chp'], b=4, fuel_mj=22, return_mj=11)
        self.assert_fields(second['after']['reactor'], S=2, T='5/6')
        self.assertEqual(second['after']['holder']['V'], 2)
        self.assertEqual(second['after']['aux']['stock'], 6)
        self.assertEqual(second['after']['media']['filter']['balance'], 2)

    def test_independent_reactor_inventory_and_exact_unlock(self):
        normal, = self.route('reactor-normal')
        failed, = self.route('reactor-failure')
        self.assert_fields(normal['after']['reactor'], A=1, feed_state='open', T=1)
        self.assertEqual(normal['entries']['feed']['actual']['kg'], 4)
        self.assertEqual(normal['entries']['heat']['source']['boundary'], {'id': 'heat-1', 'mj': 6})
        self.assertEqual(failed['reasons'], ['insufficient_inventory'])
        self.assertEqual(failed['after']['batches']['丙']['kg'], 3)
        self.assert_fields(failed['entries']['raw'], V=0, x=None)
        self.persisted('reactor', 'reactor-normal', normal)
        self.persisted('reactor', 'reactor-failure', failed)

    def test_independent_gas_exact_capacity_dryer_and_zero_methane(self):
        normal, = self.route('gas-normal')
        failed, = self.route('gas-failure')
        gas = normal['entries']['gas']
        self.assert_fields(gas, B=4, retained=6)
        self.assertEqual(gas['vent']['V'], 0)
        self.assertEqual(gas['withdrawal']['V'], 4)
        self.assertEqual(normal['after']['media']['dryer']['balance'], 0)
        gas = failed['entries']['gas']
        self.assert_fields(gas, B=0, captured={'sulfur': 4, 'moisture': 7})
        self.assert_fields(gas['bypass'], V=4, sulfur=0, moisture=1)
        self.assert_fields(failed['after']['holder'], V=2, pressure=104)
        self.persisted('gas', 'gas-normal', normal)
        self.persisted('gas', 'gas-failure', failed)
        self.store.load(dict(scene='inert', mode='gas'))
        inert = self.store.step('gas', command('inert', raw=dict(id='r', M=0, C=2, sulfur=0, moisture=0)))
        self.assert_fields(inert['after']['holder'], x=0, V=2, pressure=104)
        self.assertEqual(inert['entries']['gas']['B'], 0)

    def test_independent_chp_thresholds_precedence_aux_and_heat_clamps(self):
        normal, = self.route('chp-normal')
        low_heat, = self.route('chp-failure')
        low_supply, = self.route('chp-low-supply')
        self.assert_fields(normal['entries']['chp'], b=1, lhv=4, fuel_mj=4, electric_kwh='5/18', loss_mj=1)
        self.assertEqual(low_heat['reasons'], ['insufficient_heating_value'])
        self.assertEqual(low_supply['reasons'], ['insufficient_supply'])
        for name, receipt in [('chp-normal', normal), ('chp-failure', low_heat), ('chp-low-supply', low_supply)]:
            self.persisted('chp', name, receipt)
        self.store.load(dict(scene='engine', mode='chp', T=0, aux_stock=5))
        fuel = dict(id='no-fuel', B=0, x=None)
        tripped = self.store.step('chp', command('engine', fuel=fuel, demand=0, operation='trip', aux=6))
        self.assertEqual(tripped['reasons'], ['tripped', 'insufficient_aux_stock'])
        self.assert_fields(tripped['entries']['chp'], lhv=None, unmet=0)
        self.assert_fields(tripped['entries']['heat'], dissipated=0, K1=0)
        self.assertEqual(tripped['after']['aux']['stock'], 5)
        with self.assertRaisesRegex(Rejected, 'stale_generation:chp'):
            self.store.step('chp', command('engine', 2, fuel=fuel, operation='reset', fault_generation=0))
        reset = self.store.step('chp', command('engine', 2, fuel=fuel, operation='reset', fault_generation=1, demand=0))
        self.assertEqual(reset['reasons'], ['no_demand'])
        with self.assertRaisesRegex(Rejected, 'reset_requires_tripped'):
            self.store.step('chp', command('engine', 3, fuel=fuel, operation='reset', fault_generation=1))
        self.store.load(dict(scene='hot', mode='chp', aux_stock=6, T=2))
        hot = self.store.step('chp', command('hot', fuel=dict(id='rich', B=4, x=1), aux=6))
        self.assert_fields(hot['entries']['heat'], G=22, K1=12, dissipated=6, discarded=16, T1=2)
        self.assertEqual(hot['after']['aux']['stock'], 0)

    def test_feed_limits_at_equality_and_above_and_acid_clip(self):
        for name, W, S, s, reasons in [
            ('exact', 12, 32, '2/3', []), ('wet', '12.001', 0, 0, ['wet_limit']),
            ('load', '8.001', 0, 1, ['load_limit']), ('tank', 8, '32.001', 1, ['tank_limit']),
        ]:
            self.store.load(dict(scene=name, mode='reactor', S=S, batches=[dict(id='feed', kg=20, s=s, f=0)]))
            entry = self.store.step('reactor', command(name, heat=dict(id='h', mj=0),
                                                       feed=[dict(batch='feed', kg=W)]))['entries']['feed']
            self.assertEqual(entry['reasons'], reasons)
            self.assertEqual(entry['actual']['kg'], 0 if reasons else 12)
        self.store.load(dict(scene='clip', mode='reactor', A=32, D=8, S=3, T=0))
        clipped = self.store.step('reactor', command('clip', heat=dict(id='h', mj=0)))
        self.assert_fields(clipped['entries']['feed'], acid_decay=2, acid_clipped=6, R=2)
        self.assert_fields(clipped['after']['reactor'], A=32, D=0, S=1)

    def test_input_identity_history_and_reinitialization(self):
        example = fixtures.fixture('acid')
        original = example['requests'][0]
        self.store.load(example['seed'])
        with self.assertRaisesRegex(Rejected, 'tick_out_of_order'):
            self.store.step('run', {**original, 'tick': 2})
        for change, reason in [({'heat': {}}, 'unknown'), ({'demand': True}, 'invalid_quantity'),
                               ({'expected_version': '0'}, 'integer'), ({'tick': 10001}, 'integer'),
                               ({'feed': [{'batch': 'missing', 'kg': 1}]}, 'unknown_batch'),
                               ({'feed': [original['feed'][0]] * 2}, 'duplicate_batch')]:
            with self.assertRaisesRegex(Rejected, reason):
                self.store.step('run', {**original, **change})
        with self.assertRaisesRegex(Rejected, 'scene_mode_mismatch'):
            self.store.step('reactor', command('acid', heat=dict(id='h', mj=1)))
        first = self.store.step('run', original)
        equivalent = {**original, 'feed': [{**line, 'kg': '8/2'} for line in reversed(original['feed'])]}
        self.assertEqual(self.store.step('run', equivalent), first)
        with self.assertRaisesRegex(Rejected, 'request_key_conflict'):
            self.store.step('run', {**original, 'demand': 3})
        with self.assertRaisesRegex(Rejected, 'operation_identity_conflict'):
            self.store.step('run', {**original, 'key': 'replacement'})
        with self.assertRaisesRegex(Rejected, 'version_conflict'):
            self.store.step('run', {**example['requests'][1], 'expected_version': 0})
        second = self.store.step('run', example['requests'][1])
        self.assertEqual(self.store.step('run', equivalent), first)
        with Store(self.path, initialize=True) as reopened:
            self.assertEqual(reopened.load(example['seed'])['version'], 2)
            self.assertEqual(reopened.show('run', 'acid', 1)['receipt'], first)
            self.assertIsNone(reopened.show('run', 'acid', 0)['receipt'])
            self.assertEqual(reopened.show('run', 'acid')['receipt'], second)
            with self.assertRaisesRegex(Rejected, 'seed_conflict'):
                reopened.load({**example['seed'], 'T': 1})
        test_input = Path(self.temp.name) / 'invalid.json'
        for text in ('{"a":1,"a":2}', '{"a":1.0}', '{"a":NaN}'):
            test_input.write_text(text)
            with self.assertRaises(Rejected):
                read(test_input)
        for invalid in (False, -1, 1.0, '01', '0.0001', '1/0', '1000002/2', '1/1000001', '1' * 33):
            with self.assertRaises(Rejected):
                quantity(invalid)

    def test_audit_history_detects_first_changed_field(self):
        self.route('media')
        self.assertTrue(audit.check(self.store, 'media', 1)['ok'])
        self.store.db.execute("UPDATE gas_entry SET data=json_set(data,'$.vent.M',0) WHERE scene='media' AND tick=2")
        self.assertTrue(audit.check(self.store, 'media', 1)['ok'])
        self.assert_fields(audit.check(self.store, 'media'), ok=True)
        self.store.db.execute("UPDATE gas_entry SET data=json_set(data,'$.bypass.M',0) WHERE scene='media' AND tick=2")
        self.assert_fields(audit.check(self.store, 'media'), ok=False, tick=2, field='ledger.gas.bypass.M')
        self.route('media-control')
        self.store.db.execute("UPDATE holder_state SET data=json_set(data,'$.pressure',0) WHERE scene='media-control'")
        self.assert_fields(audit.check(self.store, 'media-control'), ok=False, tick=2, field='materialized.holder.pressure')

    def test_two_connections_compete_for_one_tick(self):
        example = fixtures.fixture('acid')
        self.store.load(example['seed'])
        barrier = Barrier(2, timeout=5)

        def compete(number):
            with Store(self.path, timeout=5) as store:
                self.assertEqual(store.show('run', 'acid')['version'], 0)
                barrier.wait()
                try:
                    return store.step('run', {**example['requests'][0], 'key': f'client-{number}',
                                              'operation_id': f'client-{number}'})
                except Rejected as error:
                    return str(error)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(compete, (1, 2)))
        self.assertEqual(results.count('version_conflict'), 1)
        winner = next(item for item in results if isinstance(item, dict))
        self.assertEqual(winner['after']['batches']['甲']['kg'], 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM feed_entry').fetchone()[0], 1)
        self.persisted('run', 'acid', winner)

    def test_schema_and_import_provenance(self):
        root = Path(__file__).resolve().parent.parent
        source = Path(digestion_loop.__file__).resolve()
        print(f'digestion_loop imported from {source}')
        self.assertEqual(source, root / 'digestion_loop' / '__init__.py')
        self.store.db.execute('PRAGMA user_version=99')
        for initialize in (True, False):
            with self.assertRaisesRegex(Rejected, 'unknown_database_schema'):
                self.open(initialize=initialize)

    def test_cli_init_independent_paths_demo_and_audit_codes(self):
        executable = sys.executable or str(Path('/proc/self/exe').resolve())

        def invoke(*args, expected=0):
            argv = [executable, '-B', '-m', 'digestion_loop', '--db', str(self.path), *args]
            result = subprocess.run(argv, cwd=Path(__file__).resolve().parent.parent,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
            return json.loads(result.stdout)
        self.assertEqual(invoke('init')['schema'], 1)
        for mode, name, expected_reason in [('reactor', 'reactor-normal', []),
                ('reactor', 'reactor-failure', ['insufficient_inventory']), ('gas', 'gas-normal', []),
                ('gas', 'gas-failure', ['bypass_impurity']), ('chp', 'chp-normal', []),
                ('chp', 'chp-failure', ['insufficient_heating_value'])]:
            request, = invoke('fixture', name)['requests']
            path = Path(self.temp.name) / 'request.json'
            path.write_text(json.dumps(request), encoding='utf-8')
            receipt = invoke(mode, 'step', '--file', str(path))
            self.assertEqual(invoke(mode, 'show', name)['receipt'], receipt)
            self.assertEqual(receipt['reasons'], expected_reason)
        first = invoke('demo')
        self.assertEqual(len(first['groups']), 3)
        self.assertEqual(invoke('demo'), first)
        self.assertTrue(invoke('audit')['ok'])
        invoke('run', 'show', 'missing', expected=2)
        with self.store.transaction():
            invoke('fixture', 'chp-low-supply', expected=3)
        self.store.db.execute("UPDATE raw_packet SET data='{}' WHERE scene='acid' AND tick=1")
        self.assertFalse(invoke('audit', 'acid', expected=4)['ok'])

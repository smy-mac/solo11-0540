import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from digestion_loop import audit, incident_replay
from digestion_loop.inputs import Rejected
from digestion_loop.store import Store

SEED = dict(mode='run', S=12, T=1, V=4, x='1/2', F=6, aux_stock=6)
DEMAND = dict(tick=1, operation='demand')
AUX = dict(tick=1, operation='aux')
TRIP = dict(tick=1, operation='operation')
RESET = dict(tick=2, operation='operation')


def command(scene, tick, **actions):
    return dict(scene=scene, tick=tick, key=f'key-{tick}', operation_id=f'op-{tick}',
                expected_version=tick - 1, **actions)


class IncidentReplay(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'replay.sqlite'
        self.store = Store(self.path, initialize=True)
        self.addCleanup(self.store.db.close)

    def assert_fields(self, value, **expected):
        self.assertEqual({key: value[key] for key in expected}, expected)

    def source_bypass(self, scene='source-bypass'):
        """Two ticks: gas request plus aux heat, then both requests zeroed."""
        self.store.load(dict(SEED, scene=scene))
        self.store.step('run', command(scene, 1, demand=3, aux=6))
        self.store.step('run', command(scene, 2, demand=0, aux=0))
        return scene

    def source_paired(self, scene='source-paired'):
        """Two ticks: aux heat plus trip, then reset by fault generation."""
        self.store.load(dict(SEED, scene=scene))
        self.store.step('run', command(scene, 1, demand=0, aux=6, operation='trip'))
        self.store.step('run', command(scene, 2, demand=0, aux=0,
                                       operation='reset', fault_generation=1))
        return scene

    def test_bypass_drill_commit_selection_and_followup(self):
        source = self.source_bypass()
        request = dict(source=source, tick=2, scene='drill-bypass',
                       omittable=[DEMAND, AUX], control=[DEMAND, AUX])
        receipt = incident_replay.replay(self.store, request)
        # Both single-retention candidates qualify; the tie keeps withdrawable gas.
        self.assertEqual(receipt['retained'], [AUX])
        self.assertEqual(receipt['omitted'], [DEMAND])
        self.assertEqual(receipt['selection']['rule'], 'fewest_retained_then_most_withdrawable')
        candidates = receipt['selection']['candidates']
        self.assertEqual(len(candidates), 2)
        self.assert_fields(candidates[0], holder_V=6, withdrawable=4)
        self.assert_fields(candidates[1], holder_V=3, withdrawable=1)
        self.assertEqual(candidates[0]['omitted'], [DEMAND])
        self.assertEqual(candidates[1]['omitted'], [AUX])
        # Forward reproduces the incident; the control turns cold and admits all.
        self.assert_fields(receipt['forward'], warm=True, ready=True)
        self.assertEqual(receipt['forward']['raw'], {'M': 3, 'C': 1, 'V': 4})
        self.assertEqual(receipt['forward']['bypass'], {'M': 3, 'C': 1, 'V': 4})
        self.assertEqual(receipt['forward']['admitted'], {'M': 0, 'C': 0, 'V': 0})
        self.assert_fields(receipt['forward']['holder'], V=6, x='5/8', withdrawable=4)
        self.assert_fields(receipt['control'], warm=False, ready=True)
        self.assertEqual(receipt['control']['raw'], {'M': 1, 'C': 1, 'V': 2})
        self.assertEqual(receipt['control']['bypass'], {'M': 0, 'C': 0, 'V': 0})
        self.assertEqual(receipt['control']['admitted'], {'M': 1, 'C': 1, 'V': 2})
        # Repeating the same application returns the original receipt.
        self.assertEqual(incident_replay.replay(self.store, request), receipt)
        # The association of source, cutoff and trade-off is persisted.
        row = self.store.db.execute(
            'SELECT source,cutoff FROM incident_replay WHERE scene=?',
            ('drill-bypass',)).fetchone()
        self.assertEqual(tuple(row), (source, 2))
        # The committed drill is queryable: seed, request identity and entries.
        shown = self.store.show('run', 'drill-bypass')
        self.assertEqual(shown['version'], 2)
        self.assert_fields(shown['state']['holder'], V=6, x='5/8')
        self.assertEqual(shown['state']['aux']['stock'], 0)
        self.assertEqual(self.store.show('run', 'drill-bypass', 0)['state']['reactor']['S'], 12)
        first = self.store.show('run', 'drill-bypass', 1)['receipt']
        self.assert_fields(first, key='key-1', operation_id='op-1')
        self.assertEqual(first['entries']['chp']['demand'], 0)
        self.assertEqual(first['entries']['aux']['used'], 6)
        second = self.store.show('run', 'drill-bypass', 2)['receipt']
        self.assert_fields(second, key='key-2', operation_id='op-2')
        self.assertEqual(second['entries']['gas']['bypass']['M'], 3)
        self.assertEqual(second['entries']['gas']['bypass']['C'], 1)
        original = self.store.show('run', source, 2)['receipt']
        self.assertEqual(original['entries']['gas']['bypass']['M'], 3)
        self.assertEqual(original['entries']['gas']['bypass']['C'], 1)
        # Reopen the ledger and continue with a plain run step for tick three.
        self.store.db.close()
        with Store(self.path) as reopened:
            third = reopened.step('run', command('drill-bypass', 3, demand=2, aux=0))
            self.assertEqual(third['entries']['chp']['b'], 2)
            self.assertTrue(audit.check(reopened, 'drill-bypass')['ok'])
            self.assertTrue(audit.check(reopened, source)['ok'])

    def test_paired_trip_reset_drill(self):
        source = self.source_paired()
        receipt = incident_replay.replay(self.store, dict(
            source=source, tick=2, scene='drill-paired',
            omittable=[AUX, TRIP, RESET], control=[AUX]))
        # Trip and reset only qualify when dropped together; aux heat stays.
        self.assertEqual(receipt['retained'], [AUX])
        self.assertEqual(receipt['omitted'], [TRIP, RESET])
        self.assertEqual(len(receipt['selection']['candidates']), 1)
        self.assert_fields(receipt['forward'], warm=True, ready=True)
        self.assertEqual(receipt['forward']['bypass'], {'M': 3, 'C': 1, 'V': 4})
        self.assert_fields(receipt['control'], warm=False)
        self.assertEqual(receipt['control']['admitted'], {'M': 1, 'C': 1, 'V': 2})
        shown = self.store.show('run', 'drill-paired')
        self.assertEqual(shown['version'], 2)
        self.assertEqual(shown['state']['chp']['status'], 'ready')
        self.assertEqual(shown['state']['aux']['stock'], 0)
        first = self.store.show('run', 'drill-paired', 1)['receipt']
        self.assertEqual(first['entries']['chp']['operation'], 'hold')
        self.assertEqual(first['entries']['aux']['used'], 6)
        second = self.store.show('run', 'drill-paired', 2)['receipt']
        self.assertEqual(second['entries']['chp']['operation'], 'hold')
        # A plain follow-up step settles and the ledger passes audit.
        third = self.store.step('run', command('drill-paired', 3, demand=2, aux=0))
        self.assertEqual(third['entries']['chp']['b'], 2)
        self.assertTrue(audit.check(self.store, 'drill-paired')['ok'])
        self.assertTrue(audit.check(self.store, source)['ok'])

    def test_unqualified_control_rejected_and_name_reusable(self):
        source = self.source_paired()
        with self.assertRaisesRegex(Rejected, 'no_qualifying_pair'):
            incident_replay.replay(self.store, dict(
                source=source, tick=2, scene='drill-reused',
                omittable=[TRIP, RESET], control=[TRIP, RESET]))
        # Nothing was committed: the new scene stays unknown to queries.
        with self.assertRaisesRegex(Rejected, 'unknown_scene'):
            self.store.show('run', 'drill-reused')
        self.assertIsNone(self.store.db.execute(
            'SELECT 1 FROM incident_replay WHERE scene=?', ('drill-reused',)).fetchone())
        # The same name still works with a qualified application.
        receipt = incident_replay.replay(self.store, dict(
            source=source, tick=2, scene='drill-reused',
            omittable=[AUX, TRIP, RESET], control=[AUX]))
        self.assertEqual(receipt['retained'], [AUX])
        self.assertEqual(self.store.show('run', 'drill-reused')['version'], 2)
        self.assertTrue(audit.check(self.store, 'drill-reused')['ok'])

    def test_request_validation(self):
        source = self.source_bypass()
        base = dict(source=source, tick=2, scene='drill-x', omittable=[DEMAND], control=[DEMAND])
        many = [dict(tick=tick, operation=kind) for tick in (1, 2, 3) for kind in
                ('feed', 'replace_filter', 'replace_dryer', 'demand', 'aux', 'operation')]
        for change, reason in [
            (dict(source='drill-x'), 'replay_scene_conflict'),
            (dict(tick=3), 'incident_tick_out_of_range'),
            (dict(tick=25), 'integer_out_of_range'),
            (dict(omittable=[DEMAND, DEMAND], control=[]), 'duplicate_omittable_operation'),
            (dict(omittable=[dict(tick=1, operation='heat')], control=[]),
             'unknown_omittable_operation'),
            (dict(omittable=[dict(tick=3, operation='demand')], control=[]),
             'omittable_tick_out_of_range'),
            (dict(omittable=[dict(tick=1, operation='feed')], control=[]),
             'omittable_operation_absent'),
            (dict(control=[AUX]), 'control_group_not_subset'),
            (dict(omittable=many[:13], control=[]), 'too_many_omittable_operations'),
        ]:
            with self.assertRaisesRegex(Rejected, reason, msg=str(change)):
                incident_replay.replay(self.store, {**base, **change})
        with self.assertRaisesRegex(Rejected, 'unknown_scene'):
            incident_replay.replay(self.store, {**base, 'source': 'missing'})
        self.store.load(dict(scene='gas-only', mode='gas'))
        with self.assertRaisesRegex(Rejected, 'scene_mode_mismatch'):
            incident_replay.replay(self.store, {**base, 'source': 'gas-only'})
        self.assertTrue(audit.check(self.store, source)['ok'])

    def test_source_incident_must_be_warm_ready_bypass(self):
        self.store.load(dict(SEED, scene='source-cold'))
        self.store.step('run', command('source-cold', 1, demand=0, aux=0))
        self.store.step('run', command('source-cold', 2, demand=0, aux=0))
        with self.assertRaisesRegex(Rejected, 'source_incident_unqualified:cold'):
            incident_replay.replay(self.store, dict(
                source='source-cold', tick=2, scene='drill-cold', omittable=[], control=[]))
        self.store.load(dict(SEED, scene='source-tripped'))
        self.store.step('run', command('source-tripped', 1, demand=0, aux=6, operation='trip'))
        self.store.step('run', command('source-tripped', 2, demand=0, aux=0))
        with self.assertRaisesRegex(Rejected, 'source_incident_unqualified:tripped'):
            incident_replay.replay(self.store, dict(
                source='source-tripped', tick=2, scene='drill-tripped',
                omittable=[TRIP], control=[]))
        for scene in ('drill-cold', 'drill-tripped'):
            with self.assertRaisesRegex(Rejected, 'unknown_scene'):
                self.store.show('run', scene)

    def test_cli_replay_entry(self):
        executable = sys.executable or str(Path('/proc/self/exe').resolve())

        def invoke(*args, expected=0):
            argv = [executable, '-B', '-m', 'digestion_loop', '--db', str(self.path), *args]
            result = subprocess.run(argv, cwd=Path(__file__).resolve().parent.parent,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
            return json.loads(result.stdout)

        def write(name, data):
            path = Path(self.temp.name) / name
            path.write_text(json.dumps(data), encoding='utf-8')
            return str(path)

        invoke('init', '--file', write('seed.json', dict(SEED, scene='cli-source')))
        invoke('run', 'step', '--file', write('tick1.json', command('cli-source', 1, demand=3, aux=6)))
        invoke('run', 'step', '--file', write('tick2.json', command('cli-source', 2, demand=0, aux=0)))
        receipt = invoke('replay', '--file', write('replay.json', dict(
            source='cli-source', tick=2, scene='cli-drill',
            omittable=[DEMAND, AUX], control=[DEMAND, AUX])))
        self.assertEqual(receipt['omitted'], [DEMAND])
        self.assertEqual(receipt['retained'], [AUX])
        self.assertEqual(invoke('run', 'show', 'cli-drill')['version'], 2)
        self.assertTrue(invoke('audit', 'cli-drill')['ok'])
        invoke('replay', '--file', write('denied.json', dict(
            source='cli-source', tick=2, scene='cli-denied',
            omittable=[TRIP], control=[TRIP])), expected=2)
        invoke('run', 'show', 'cli-denied', expected=2)

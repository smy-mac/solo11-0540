"""SQLite transaction boundary, materialized domain state and event replay."""
from contextlib import contextmanager
from fractions import Fraction
import json
import sqlite3

from . import inputs, model
from .inputs import Rejected, dump

SCHEMA_VERSION = 1
STATE_TABLES = {
    'reactor': 'reactor_state', 'batches': 'batch_stock', 'media': 'media_state',
    'holder': 'holder_state', 'chp': 'chp_state', 'aux': 'aux_stock',
}
MULTI = {'batches', 'media'}
ENTRY_TABLES = {
    'feed': 'feed_entry', 'raw': 'raw_packet', 'gas': 'gas_entry',
    'replace_filter': 'media_change', 'replace_dryer': 'media_change',
    'chp': 'energy_entry', 'aux': 'aux_entry', 'heat': 'heat_entry',
}
STATE_NUMBERS = {
    'reactor': ('S', 'A', 'D', 'T'), 'batches': ('kg', 's', 'f'),
    'media': ('balance',), 'holder': ('M', 'C', 'V', 'pressure', 'x'),
    'chp': ('T',), 'aux': ('stock',),
}


def fractions(data, keys):
    return {**data, **{key: Fraction(data[key]) for key in keys
                       if key in data and data[key] is not None}}


def load_seed(text):
    data = fractions(json.loads(text), ('S', 'A', 'D', 'T', 'F', 'J', 'V', 'x', 'aux_stock'))
    if 'batches' in data:
        data['batches'] = {key: fractions(row, STATE_NUMBERS['batches'])
                           for key, row in data['batches'].items()}
    return data


def load_command(text):
    data = fractions(json.loads(text), ('aux', 'request', 'demand'))
    if 'feed' in data:
        data['feed'] = [fractions(row, ('kg',)) for row in data['feed']]
    for key, keys in {'heat': ('mj',), 'raw': ('M', 'C', 'sulfur', 'moisture'),
                      'fuel': ('B', 'x')}.items():
        if key in data:
            data[key] = fractions(data[key], keys)
    return data


def difference(expected, actual, path):
    if type(expected) is not type(actual):
        return path
    if isinstance(expected, dict):
        missing_or_extra = expected.keys() ^ actual.keys()
        if missing_or_extra:
            return f'{path}.{min(missing_or_extra)}'
        for key in sorted(expected):
            field = difference(expected[key], actual[key], f'{path}.{key}')
            if field:
                return field
    elif isinstance(expected, list):
        for index, (left, right) in enumerate(zip(expected, actual)):
            field = difference(left, right, f'{path}[{index}]')
            if field:
                return field
        if len(expected) != len(actual):
            return f'{path}.length'
    elif expected != actual:
        return path
    return None


class Store:
    def __init__(self, path, *, initialize=False, after_gas=None, timeout=1):
        if initialize or str(path) == ':memory:':
            self.db = sqlite3.connect(path, timeout=timeout, isolation_level=None)
        else:
            from pathlib import Path
            uri = Path(path).resolve().as_uri()
            self.db = sqlite3.connect(uri + '?mode=rw', uri=True, timeout=timeout, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.after_gas = after_gas
        try:
            self.db.execute('PRAGMA foreign_keys=ON')
            if initialize:
                self.initialize()
            self.verify_schema()
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    @contextmanager
    def transaction(self, write=True):
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise

    def verify_schema(self):
        if self.db.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
            raise Rejected('unknown_database_schema')

    def initialize(self):
        with self.transaction():
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version:
                self.verify_schema()
                return
            if self.db.execute("SELECT 1 FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'").fetchone():
                raise Rejected('unknown_database_schema')
            self.db.execute('''CREATE TABLE scenario (
                scene TEXT PRIMARY KEY, mode TEXT NOT NULL, seed TEXT NOT NULL,
                model INTEGER NOT NULL, version INTEGER NOT NULL)''')
            self.db.execute('''CREATE TABLE event (
                scene TEXT NOT NULL REFERENCES scenario(scene), tick INTEGER NOT NULL,
                request_key TEXT NOT NULL, operation_id TEXT NOT NULL, command TEXT NOT NULL,
                receipt TEXT, PRIMARY KEY(scene,tick), UNIQUE(scene,request_key),
                UNIQUE(scene,operation_id))''')
            self.db.execute('''CREATE TABLE snapshot (
                scene TEXT NOT NULL REFERENCES scenario(scene), version INTEGER NOT NULL,
                data TEXT NOT NULL, PRIMARY KEY(scene,version))''')
            for table in STATE_TABLES.values():
                self.db.execute(f'''CREATE TABLE {table} (
                    scene TEXT NOT NULL REFERENCES scenario(scene), identity TEXT NOT NULL,
                    data TEXT NOT NULL, PRIMARY KEY(scene,identity))''')
            for table in sorted(set(ENTRY_TABLES.values())):
                self.db.execute(f'''CREATE TABLE {table} (
                    scene TEXT NOT NULL, tick INTEGER NOT NULL, kind TEXT NOT NULL,
                    data TEXT NOT NULL, PRIMARY KEY(scene,tick,kind),
                    FOREIGN KEY(scene,tick) REFERENCES event(scene,tick))''')
            self.db.execute('''CREATE TABLE handoff (
                scene TEXT PRIMARY KEY REFERENCES scenario(scene),
                source_scene TEXT NOT NULL,
                source_version INTEGER NOT NULL,
                principle TEXT NOT NULL,
                spec TEXT NOT NULL,
                plan TEXT NOT NULL)''')
            self.db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')

    def scenario(self, scene):
        row = self.db.execute('SELECT * FROM scenario WHERE scene=?', (scene,)).fetchone()
        if row is None:
            raise Rejected('unknown_scene')
        if row['model'] != model.MODEL_VERSION:
            raise Rejected('unknown_model_version')
        return row

    def load(self, data):
        seed = inputs.seed(data)
        scene, mode = seed['scene'], seed['mode']
        with self.transaction():
            row = self.db.execute('SELECT * FROM scenario WHERE scene=?', (scene,)).fetchone()
            if row is not None:
                self.scenario(scene)
                if row['seed'] != dump(seed):
                    raise Rejected('seed_conflict')
                return {'scene': scene, 'mode': mode, 'version': row['version']}
            state = model.initial(seed)
            self.db.execute('INSERT INTO scenario VALUES (?,?,?,?,0)',
                            (scene, mode, dump(seed), model.MODEL_VERSION))
            self.db.execute('INSERT INTO snapshot VALUES (?,0,?)', (scene, dump(state)))
            for domain, value in state.items():
                self.write_state(scene, domain, value)
            return {'scene': scene, 'mode': mode, 'version': 0}

    def write_state(self, scene, domain, value):
        items = value.items() if domain in MULTI else [('', value)]
        table = STATE_TABLES[domain]
        self.db.executemany(f'''INSERT INTO {table} VALUES (?,?,?)
            ON CONFLICT(scene,identity) DO UPDATE SET data=excluded.data''',
                            ((scene, key, dump(data)) for key, data in items))

    def materialized(self, scene, mode, *, exact=True):
        expected = {'reactor': {'reactor', 'batches'}, 'gas': {'holder', 'media'},
                    'chp': {'chp', 'aux'}, 'run': set(STATE_TABLES)}[mode]
        result = {}
        for domain, table in STATE_TABLES.items():
            rows = self.db.execute(f'SELECT identity,data FROM {table} WHERE scene=?', (scene,))
            values = {row['identity']: json.loads(row['data']) for row in rows}
            if exact:
                values = {key: fractions(value, STATE_NUMBERS[domain])
                          for key, value in values.items()}
            if domain in MULTI:
                if values or domain in expected:
                    result[domain] = values
            elif '' in values:
                result[domain] = values.pop('')
            if values and domain not in MULTI:
                result[f'unexpected_{domain}'] = values
        return result

    @staticmethod
    def receipt(mode, command, before, after, entries):
        tick = command['tick']
        scene = command['scene']
        reasons = [reason for entry in entries.values() for reason in entry.get('reasons', [])]
        return dict(scene=scene, mode=mode, tick=tick, old_version=tick - 1, version=tick,
                    key=command['key'], operation_id=command['operation_id'],
                    reasons=reasons, before=before, after=after,
                    entries={key: {**value, 'entry_id': [scene, tick, key]}
                             for key, value in entries.items()})

    def step(self, mode, data):
        command = inputs.request(mode, data)
        scene, tick = command['scene'], command['tick']
        canonical = dump(command)
        with self.transaction():
            row = self.scenario(scene)
            if row['mode'] != mode:
                raise Rejected('scene_mode_mismatch')
            old = self.db.execute('SELECT command,receipt FROM event WHERE scene=? AND request_key=?',
                                  (scene, command['key'])).fetchone()
            if old is not None:
                if old['command'] != canonical:
                    raise Rejected('request_key_conflict')
                return json.loads(old['receipt'])
            if self.db.execute('SELECT 1 FROM event WHERE scene=? AND operation_id=?',
                               (scene, command['operation_id'])).fetchone():
                raise Rejected('operation_identity_conflict')
            if command['expected_version'] != row['version']:
                raise Rejected('version_conflict')
            if tick != row['version'] + 1:
                raise Rejected('tick_out_of_order')
            from . import heat_handoff
            heat_handoff.guard(self, command)
            self.db.execute('INSERT INTO event VALUES (?,?,?,?,?,NULL)',
                            (scene, tick, command['key'], command['operation_id'], canonical))
            before = self.materialized(scene, mode)
            after, entries = model.advance(before, command)
            for domains, kinds in ((('reactor', 'batches'), ('feed', 'raw')),
                                   (('media', 'holder'), ('replace_filter', 'replace_dryer', 'gas')),
                                   (('chp', 'aux'), ('chp', 'aux', 'heat'))):
                for domain in domains:
                    if domain in after:
                        self.write_state(scene, domain, after[domain])
                for kind in kinds:
                    if kind in entries:
                        table = ENTRY_TABLES[kind]
                        self.db.execute(f'INSERT INTO {table} VALUES (?,?,?,?)',
                                        (scene, tick, kind, dump(entries[kind])))
                if domains == ('media', 'holder') and mode == 'run' and self.after_gas:
                    self.after_gas()
            self.db.execute('INSERT INTO snapshot VALUES (?,?,?)', (scene, tick, dump(after)))
            receipt = self.receipt(mode, command, before, after, entries)
            self.db.execute('UPDATE event SET receipt=? WHERE scene=? AND tick=?',
                            (dump(receipt), scene, tick))
            self.db.execute('UPDATE scenario SET version=? WHERE scene=?', (tick, scene))
            return inputs.wire(receipt)

    def show(self, mode, scene, version=None):
        with self.transaction(write=False):
            row = self.scenario(scene)
            if row['mode'] != mode:
                raise Rejected('scene_mode_mismatch')
            version = self.resolve_version(row, version)
            snapshot = self.snapshot(scene, version)
            receipt = None
            if version:
                event = self.db.execute('SELECT receipt FROM event WHERE scene=? AND tick=?',
                                        (scene, version)).fetchone()
                receipt = json.loads(event['receipt']) if event else None
            return dict(scene=scene, mode=mode, version=version, model=row['model'],
                        state=snapshot, receipt=receipt)

    @staticmethod
    def resolve_version(row, version):
        return row['version'] if version is None else inputs.integer(version, 0, row['version'])

    def snapshot(self, scene, version):
        row = self.db.execute('SELECT data FROM snapshot WHERE scene=? AND version=?',
                              (scene, version)).fetchone()
        return json.loads(row['data']) if row else None

    def ledger(self, scene, tick):
        entries = {}
        for table in sorted(set(ENTRY_TABLES.values())):
            rows = self.db.execute(f'SELECT kind,data FROM {table} WHERE scene=? AND tick=?',
                                   (scene, tick))
            for row in rows:
                kind = row['kind']
                identity = kind if ENTRY_TABLES.get(kind) == table else f'{table}.{kind}'
                entries[identity] = json.loads(row['data'])
        return entries

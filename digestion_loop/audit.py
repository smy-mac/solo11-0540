"""Replay committed commands and verify each physical balance."""
import json

from . import model
from .inputs import wire
from .store import difference, load_command, load_seed


def balance_checks(before, after, entries):
    if 'feed' in entries:
        feed, raw = entries['feed'], entries['raw']
        debit = sum(row['debit_kg'] for row in feed['lines'])
        yield 'wet_kg', debit == feed['actual']['kg'] == sum(
            item['kg'] - after['batches'][key]['kg'] for key, item in before['batches'].items())
        yield 'residual_kg', debit == feed['residual_kg'] + feed['actual']['L']
        yield 'tank_U', before['reactor']['S'] + feed['actual']['L'] == after['reactor']['S'] + raw['V']
    if 'gas' in entries:
        gas = entries['gas']
        for medium, (_, _, impurity) in model.gas.MEDIA.items():
            change = entries.get(f'replace_{medium}', {})
            capture = gas['captured'][impurity]
            yield impurity, gas['raw'][impurity] == capture + gas['bypass'][impurity]
            yield medium, before['media'][medium]['balance'] + change.get('installed', 0) == (
                after['media'][medium]['balance'] + capture + change.get('retired', 0))
        for species in ('M', 'C'):
            yield species, before['holder'][species] + gas['raw'][species] == (
                after['holder'][species] + gas['bypass'][species] + gas['vent'][species]
                + gas['withdrawal'][species])
        if 'chp' in entries:
            yield 'fuel_withdrawal', entries['chp']['b'] == gas['withdrawal']['V']
    if 'chp' in entries:
        chp, aux = entries['chp'], entries['aux']
        yield 'fuel_energy', chp['fuel_mj'] == chp['electric_mj'] + chp['return_mj'] + chp['loss_mj']
        yield 'aux_stock', before['aux']['stock'] == aux['used'] + after['aux']['stock']
    if 'heat' in entries:
        heat = entries['heat']
        yield 'heat_storage', heat['K'] + heat['G'] == heat['K1'] + heat['dissipated'] + heat['discarded']


def check(store, scene, version=None):
    with store.transaction(write=False):
        row = store.scenario(scene)
        target = store.resolve_version(row, version)
        mode = row['mode']

        def failure(tick, field):
            return dict(ok=False, scene=scene, through_version=target, tick=tick, field=field)

        try:
            seed = load_seed(row['seed'])
            field = difference({'scene': scene, 'mode': mode},
                               {key: seed[key] for key in ('scene', 'mode')}, 'seed')
            if field:
                return failure(0, field)
            state = model.initial(seed)
        except (ValueError, TypeError, KeyError, ZeroDivisionError):
            return failure(0, 'seed')
        tick, stage = 0, 'snapshot'
        try:
            field = difference(wire(state), store.snapshot(scene, 0), 'snapshot')
            if field:
                return failure(0, field)
            events = store.db.execute('SELECT * FROM event WHERE scene=? AND tick<=? ORDER BY tick',
                                      (scene, target))
            for tick in range(1, target + 1):
                stage = 'event'
                event = events.fetchone()
                if event is None or event['tick'] != tick:
                    return failure(tick, 'event.tick')
                command = load_command(event['command'])
                expected_header = dict(scene=scene, tick=tick, expected_version=tick - 1,
                                       key=event['request_key'], operation_id=event['operation_id'])
                field = difference(expected_header, {key: command.get(key) for key in expected_header}, 'event')
                if field:
                    return failure(tick, field)
                after, entries = model.advance(state, command)
                for key, balanced in balance_checks(state, after, entries):
                    if not balanced:
                        return failure(tick, f'balance.{key}')
                stage = 'ledger'
                field = difference(wire(entries), store.ledger(scene, tick), stage)
                if field:
                    return failure(tick, field)
                stage = 'snapshot'
                field = difference(wire(after), store.snapshot(scene, tick), stage)
                if field:
                    return failure(tick, field)
                stage = 'receipt'
                receipt = store.receipt(mode, command, state, after, entries)
                field = difference(wire(receipt), json.loads(event['receipt']), stage)
                if field:
                    return failure(tick, field)
                state = after
            if target == row['version']:
                for table, column in (('event', 'tick'), ('snapshot', 'version')):
                    extra = store.db.execute(f'SELECT MIN({column}) FROM {table} WHERE scene=? AND {column}>?',
                                             (scene, target)).fetchone()[0]
                    if extra is not None:
                        return failure(extra, f'{table}.{column}')
                stage = 'materialized'
                field = difference(wire(state), store.materialized(scene, mode, exact=False), stage)
                if field:
                    return failure(target, field)
        except (ValueError, TypeError, KeyError, ZeroDivisionError):
            return failure(tick, stage)
        return dict(ok=True, scene=scene, through_version=target, model=row['model'])

"""One-hour orchestration shared by commands and replay."""
from copy import deepcopy

from . import chp, gas, reactor

MODEL_VERSION = 1


def initial(seed):
    state = {}
    if 'S' in seed:
        state['reactor'] = {key: seed[key] for key in ('S', 'A', 'D', 'T', 'feed_state')}
        state['reactor']['heat_source'] = None
        state['batches'] = deepcopy(seed['batches'])
    if 'V' in seed:
        state['holder'] = {**gas.split(seed['V'], seed['x']), 'x': seed['x'],
                           'pressure': 100 + 2 * seed['V']}
        state['media'] = {}
        for medium, (key, _, _) in gas.MEDIA.items():
            balance = seed[key]
            state['media'][medium] = dict(balance=balance, generation=seed[f'{medium}_generation'],
                                          status='available' if balance else 'depleted')
    if 'aux_stock' in seed:
        state['chp'] = dict(status=seed['chp_state'], generation=seed['fault_generation'])
        if seed['mode'] == 'chp':
            state['chp'].update(T=seed['T'], heat_source=None)
        state['aux'] = {'stock': seed['aux_stock']}
    return state


def advance(before, command):
    after = deepcopy(before)
    entries = {}
    if 'media' in after:
        replacements = gas.prepare(after['media'], command)
        entries.update({f'replace_{key}': item for key, item in replacements.items()})
    if 'chp' in after:
        chp.prepare(after['chp'], command)
    if 'reactor' in after:
        after['reactor'], entries['feed'], entries['raw'] = reactor.convert(
            before['reactor'], after['batches'], command)
    if 'holder' in after:
        raw = entries.get('raw', command.get('raw'))
        entries['gas'] = gas.receive(before['holder'], after['media'], raw)
    if 'chp' in after:
        fuel = command.get('fuel')
        if 'gas' in entries:
            route = entries['gas']
            fuel = {'id': route['raw']['id'], 'B': route['B'], 'x': route['x']}
        engine, aux = chp.settle(after['chp'], before['aux']['stock'], command, fuel)
        after['aux']['stock'] = aux['after']
        entries.update(chp=engine, aux=aux)
        amount = engine['b']
    elif 'gas' in entries:
        amount = min(command['request'], entries['gas']['B'])
        entries['gas']['requested_withdrawal'] = command['request']
    if 'gas' in entries:
        after['holder'] = gas.withdraw(entries['gas'], amount)
    if 'reactor' in after or 'chp' in after:
        thermal = 'reactor' if 'reactor' in after else 'chp'
        source = {'tick': command['tick']}
        if 'heat' in command:
            source['boundary'] = command['heat']
            supplied = command['heat']['mj']
        else:
            source['entries'] = ['chp', 'aux']
            supplied = entries['chp']['return_mj'] + entries['aux']['used']
        entries['heat'] = chp.heat(before[thermal]['T'], supplied, source)
        after[thermal].update(T=entries['heat']['T1'], heat_source=source)
    return after, entries

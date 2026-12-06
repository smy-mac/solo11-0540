"""Cut a minimal raw-gas bypass drill from a recorded joint scenario.

The instructor names a recorded ``run`` scenario, the incident tick carrying a
non-zero impurity bypass, a fresh scenario name and the pre-incident operations
that may be dropped.  Every subset of the omittable operations is replayed from
the source seed: the forward run must reach the incident tick without refusal
and reproduce a ready engine, a warm reactor and the source's bypassed methane
and carbon dioxide.  Each candidate is paired with a control that additionally
drops the still-retained requests named in the control group; the control must
reach the incident tick, turn cold and admit all of its non-zero raw gas.
Among qualifying pairs the fewest retained operations win, ties keep the most
immediately withdrawable holder gas so the crew can practise withdrawal, and
remaining ties break lexicographically.  Only the chosen forward run is
committed as an independent scenario; control entries stay in the receipt as
evidence.
"""
from fractions import Fraction
from itertools import combinations
import json

from . import inputs, model
from .inputs import Rejected, dump, wire
from .store import load_command, load_seed

MAX_TICKS = 24
MAX_OMITTABLE = 12
KINDS = ('feed', 'replace_filter', 'replace_dryer', 'demand', 'aux', 'operation')
RULE = 'fewest_retained_then_most_withdrawable'
BASIS = ('入选组合保留的可省操作最少；并列时保留事故拍末柜内立即可取气量较多的一组，'
         '让学员随即用余气练习取气；仍并列时按拍号与操作名的字典序取前。')


def operation_item(value):
    inputs.fields(value, ('tick', 'operation'))
    tick = inputs.integer(value['tick'], 1, 10000)
    kind = inputs.name(value['operation'])
    if kind not in KINDS:
        raise Rejected(f'unknown_omittable_operation:{kind}')
    return tick, kind


def operation_group(value, label):
    if not isinstance(value, list):
        raise Rejected(f'expected_{label}_array')
    result = [operation_item(entry) for entry in value]
    if len(result) != len(set(result)):
        raise Rejected(f'duplicate_{label}_operation')
    return set(result)


def listing(group):
    return [dict(tick=tick, operation=kind) for tick, kind in sorted(group)]


def present(command, kind):
    if kind == 'feed':
        return bool(command['feed'])
    if kind in ('replace_filter', 'replace_dryer'):
        return kind in command
    if kind == 'demand':
        return bool(command['demand'])
    if kind == 'aux':
        return bool(command['aux'])
    return command['operation'] != 'hold'


def omit(command, kinds):
    command = dict(command)
    for kind in kinds:
        if kind == 'feed':
            command['feed'] = []
        elif kind in ('replace_filter', 'replace_dryer'):
            command.pop(kind, None)
        elif kind == 'demand':
            command['demand'] = 0
        elif kind == 'aux':
            command['aux'] = 0
        else:
            command['operation'] = 'hold'
            command.pop('fault_generation', None)
    return inputs.request('run', wire(command))


def rewrite(commands, omitted):
    by_tick = {}
    for tick, kind in omitted:
        by_tick.setdefault(tick, []).append(kind)
    return [omit(command, by_tick[tick]) if tick in by_tick else command
            for tick, command in enumerate(commands, 1)]


def settle(seed, commands):
    """Replay commands from the seed; return the cutoff (entries, state) or None."""
    state = model.initial(seed)
    entries = None
    for command in commands:
        try:
            state, entries = model.advance(state, command)
        except Rejected:
            return None
    return entries, state


def section(data):
    return {key: data[key] for key in ('M', 'C', 'V')}


def incident_view(entries, state, tick):
    gas = entries['gas']
    holder = state['holder']
    return dict(tick=tick, warm=entries['feed']['warm'],
                ready=state['chp']['status'] == 'ready',
                raw=section(gas['raw']), bypass=section(gas['bypass']),
                admitted=section(gas['admitted']),
                holder=dict(V=holder['V'], x=holder['x'],
                            withdrawable=max(0, holder['V'] - 2)))


def source_target(receipt):
    entries, after = receipt['entries'], receipt['after']
    if not entries['feed']['warm']:
        raise Rejected('source_incident_unqualified:cold')
    if after['chp']['status'] != 'ready':
        raise Rejected('source_incident_unqualified:tripped')
    bypass = entries['gas']['bypass']
    if not Fraction(bypass['V']):
        raise Rejected('source_incident_unqualified:no_bypass')
    return {key: Fraction(bypass[key]) for key in ('M', 'C')}


def qualify(seed, commands, omittable, control, target, cutoff):
    cache = {}

    def settled(omitted):
        key = frozenset(omitted)
        if key not in cache:
            cache[key] = settle(seed, rewrite(commands, key))
        return cache[key]

    ordered = sorted(omittable)
    for size in range(len(ordered), -1, -1):
        winners = []
        for subset in combinations(ordered, size):
            omitted = set(subset)
            result = settled(omitted)
            if result is None:
                continue
            forward = incident_view(*result, cutoff)
            if not (forward['ready'] and forward['warm']
                    and all(forward['bypass'][key] == target[key] for key in ('M', 'C'))):
                continue
            result = settled(omitted | control)
            if result is None:
                continue
            control_view = incident_view(*result, cutoff)
            if control_view['warm'] or not control_view['raw']['V'] or control_view['bypass']['V']:
                continue
            winners.append((omitted, forward, control_view))
        if winners:
            return sorted(winners, key=lambda item: (-item[1]['holder']['withdrawable'],
                                                     -item[1]['holder']['V'], sorted(item[0])))
    raise Rejected('no_qualifying_pair')


def replay(store, data):
    inputs.fields(data, ('source', 'tick', 'scene', 'omittable', 'control'))
    source = inputs.name(data['source'])
    scene = inputs.name(data['scene'])
    if scene == source:
        raise Rejected('replay_scene_conflict')
    cutoff = inputs.integer(data['tick'], 1, MAX_TICKS)
    omittable = operation_group(data['omittable'], 'omittable')
    control = operation_group(data['control'], 'control')
    if len(omittable) > MAX_OMITTABLE:
        raise Rejected('too_many_omittable_operations')
    if not control <= omittable:
        raise Rejected('control_group_not_subset')
    if any(tick > cutoff for tick, _ in omittable):
        raise Rejected('omittable_tick_out_of_range')
    row = store.scenario(source)
    if row['mode'] != 'run':
        raise Rejected('scene_mode_mismatch')
    if cutoff > row['version']:
        raise Rejected('incident_tick_out_of_range')
    events = store.db.execute(
        'SELECT command,receipt FROM event WHERE scene=? AND tick<=? ORDER BY tick',
        (source, cutoff)).fetchall()
    commands = [{**load_command(event['command']), 'scene': scene} for event in events]
    target = source_target(json.loads(events[-1]['receipt']))
    for tick, kind in omittable:
        if not present(commands[tick - 1], kind):
            raise Rejected(f'omittable_operation_absent:{kind}@{tick}')
    seed = {**load_seed(row['seed']), 'scene': scene}
    winners = qualify(seed, commands, omittable, control, target, cutoff)
    omitted, forward, control_view = winners[0]
    receipt = {
        'scene': scene, 'mode': 'run', 'source': source, 'cutoff': cutoff,
        'omittable': listing(omittable), 'retained': listing(omittable - omitted),
        'omitted': listing(omitted), 'control_group': listing(control),
        'forward': forward, 'control': control_view,
        'selection': {
            'rule': RULE, 'basis': BASIS,
            'candidates': [dict(retained=listing(omittable - kept), omitted=listing(kept),
                                holder_V=view['holder']['V'],
                                withdrawable=view['holder']['withdrawable'])
                           for kept, view, _ in winners],
        },
    }
    with store.transaction():
        store._load(seed)
        for command in rewrite(commands, omitted):
            store._step('run', command)
        store.db.execute(
            'INSERT INTO incident_replay VALUES (?,?,?,?) ON CONFLICT(scene) DO UPDATE SET '
            'source=excluded.source, cutoff=excluded.cutoff, detail=excluded.detail',
            (scene, source, cutoff, dump(receipt)))
    return wire(receipt)

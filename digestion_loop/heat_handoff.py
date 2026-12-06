"""Heat-table handoff from a sealed ``run`` ledger to an independent reactor bench.

A handoff fixes a source joint scenario and a contiguous prefix of its first
``N`` ticks (``1 <= N <= 24``).  For every source tick the heating baseline is
the exact delivered heat ``G`` recorded on that tick's heat entry (joint
CHP return heat plus auxiliary heat actually drawn).

The independent ``reactor`` scene only reports whole-megajoule table readings.
A complete handoff sequence ``x_1..x_N`` must satisfy, at the same time:

* each ``x_t`` is the floor or the ceiling of the exact source ``G_t``
  (equal when ``G_t`` is integral);
* every committed prefix drift is strictly below 1 MJ:
  ``|sum_{t<=k} x_t - sum_{t<=k} G_t| < 1``;
* the whole-table total equals the source total rounded to the nearest whole
  megajoule, halves rounded up;
* replaying the integer readings through the same teaching thermal settlement
  (``K = 6T``, ``K1 = clamp(K + x - 6, 0, 12)``) reproduces the source
  tick-start hot/cold adjudication (``T >= 1``) for every tick and the
  hot/cold档位 left for the tick after the handoff.

Among all complete feasible sequences one stable principle selects the issued
table: ``deviation`` minimizes the sum of absolute per-tick table deviations
(贴近班报), while ``residual`` maximizes the tank heat left at handoff end
(优先留热).  During execution a reported reading is accepted only when a suffix
still completes the same handoff; otherwise the step is rejected atomically and
the ledger stays at the previous version.
"""
from fractions import Fraction
import json
from math import ceil, floor
import sqlite3
from pathlib import Path

from .inputs import Rejected, dump, wire
from .store import load_command, load_seed

LIMIT_TICKS = 24
PRINCIPLES = ('deviation', 'residual')
DEFAULT_PRINCIPLE = 'deviation'
BASIS = {
    'deviation': 'sum_abs_deviation_mj',
    'residual': 'end_tank_temperature',
}

HANDOFF_TABLE_SQL = '''CREATE TABLE IF NOT EXISTS handoff (
    scene TEXT PRIMARY KEY REFERENCES scenario(scene),
    source_scene TEXT NOT NULL,
    source_version INTEGER NOT NULL,
    principle TEXT NOT NULL,
    spec TEXT NOT NULL,
    plan TEXT NOT NULL
)'''


# ---------------------------------------------------------------------------
# Pure table / thermal planning
# ---------------------------------------------------------------------------

def round_half_up(value):
    """Nearest integer for a non-negative Fraction; exact halves round up."""
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def choices_for(g):
    lo = floor(g)
    hi = ceil(g)
    return (lo,) if lo == hi else (lo, hi)


def thermal_starts(T0, readings):
    """Tick-start warm flags and the final stored heat K=6T.

    Mirrors ``digestion_loop.chp.heat`` for a boundary heat supply:
    ``K1 = min(12, max(0, K + x - 6))``.  K stays exact Fraction even when
    a clamp boundary returns the integer 0 or 12.
    """
    k = Fraction(6) * T0
    starts = []
    for x in readings:
        starts.append(k >= 6)
        k = Fraction(min(12, max(0, k + x - 6)))
    return starts, k


def feed_signature(feed):
    """Canonical (batch, amount) signature; equivalent fractions compare equal."""
    return tuple(sorted((line['batch'], Fraction(line['kg'])) for line in feed))


def _plan_dict(readings, Gs, end_k):
    deviation = sum((abs(Fraction(x) - g) for x, g in zip(readings, Gs)), Fraction(0))
    return {
        'readings': [int(x) for x in readings],
        'deviation_mj': deviation,
        'end_K': end_k,
        'end_T': end_k / 6,
    }


def enumerate_plans(spec, prefix=(), *, thermal=True):
    """All complete reading sequences feasible for ``spec`` with fixed prefix.

    ``prefix`` is the already reported (or proposed) initial segment.  Returns
    plan dicts sorted by reading tuple for deterministic order.  With N<=24
    the adjacent-choice, prefix-drift and exact-total prunes keep the search
    small (worst case a few thousand leaves).
    """
    ticks = spec['ticks']
    n = len(ticks)
    prefix = tuple(prefix)
    if len(prefix) > n:
        return []
    Gs = [tick['G'] for tick in ticks]
    source_warm = [bool(tick['warm']) for tick in ticks]
    T0 = spec['T0']
    source_end_warm = bool(spec['end_warm'])
    lows = [floor(g) for g in Gs]
    highs = [ceil(g) for g in Gs]
    non_integer = [g != lows[i] for i, g in enumerate(Gs)]
    target_total = round_half_up(sum(Gs, Fraction(0)))
    ceil_target = target_total - sum(lows)
    non_integer_count = sum(non_integer)
    if not 0 <= ceil_target <= non_integer_count:
        return []

    plans = []

    def search(t, readings, drift, k, ceils):
        if t == n:
            if len(readings) != n or sum(readings) != target_total:
                return
            if thermal and (k >= 6) != source_end_warm:
                return
            plans.append(_plan_dict(readings, Gs, k))
            return
        g = Gs[t]
        if t < len(prefix):
            options = [prefix[t]] if prefix[t] in choices_for(g) else []
        elif g == lows[t]:
            options = [lows[t]]
        else:
            options = [lows[t], highs[t]]
        remaining_non_integer = sum(1 for j in range(t + 1, n) if non_integer[j])
        for x in options:
            next_drift = drift + Fraction(x) - g
            if abs(next_drift) >= 1:  # the bound is strictly less than 1
                continue
            if thermal and (k >= 6) != source_warm[t]:
                continue
            next_k = Fraction(min(12, max(0, k + x - 6)))
            next_ceils = ceils + (1 if non_integer[t] and x == highs[t] else 0)
            if next_ceils > ceil_target:
                continue
            if next_ceils + remaining_non_integer < ceil_target:
                continue
            search(t + 1, readings + [x], next_drift, next_k, next_ceils)

    search(0, [], Fraction(0), 6 * T0, 0)
    plans.sort(key=lambda plan: tuple(plan['readings']))
    return plans


def select_plan(plans, principle):
    if not plans:
        return None
    if principle == 'deviation':
        return min(plans, key=lambda p: (p['deviation_mj'], tuple(p['readings'])))
    if principle == 'residual':
        return min(plans, key=lambda p: (-p['end_K'], p['deviation_mj'],
                                          tuple(p['readings'])))
    raise Rejected('invalid_handoff_principle')


def plan_view(plan):
    if plan is None:
        return None
    return wire({
        'readings': plan['readings'],
        'sum_abs_deviation_mj': plan['deviation_mj'],
        'residual_heat_mj': plan['end_K'],
        'end_temperature': plan['end_T'],
    })


# ---------------------------------------------------------------------------
# Spec extraction and persistence
# ---------------------------------------------------------------------------

def ensure_table(store):
    store.db.execute(HANDOFF_TABLE_SQL)


def _handoff_row(store, scene):
    try:
        return store.db.execute('SELECT * FROM handoff WHERE scene=?', (scene,)).fetchone()
    except sqlite3.OperationalError as error:
        if 'no such table: handoff' in str(error):
            return None
        raise


def restore_spec(data):
    data['T0'] = Fraction(data['T0'])
    data['end_T'] = Fraction(data['end_T'])
    data['total_G'] = Fraction(data['total_G'])
    for tick in data['ticks']:
        tick['G'] = Fraction(tick['G'])
        tick['T_start'] = Fraction(tick['T_start'])
    return data


def extract_spec(store, source_scene, through):
    """Freeze the source prefix facts from committed run receipts/entries."""
    row = store.scenario(source_scene)
    if row['mode'] != 'run':
        raise Rejected('handoff_source_must_be_run')
    if type(through) is not int or not 1 <= through <= LIMIT_TICKS:
        raise Rejected(f'handoff_through_range:1..{LIMIT_TICKS}')
    if through > row['version']:
        raise Rejected('handoff_source_cutoff_not_sealed')
    seed = load_seed(row['seed'])
    ticks = []
    total_g = Fraction(0)
    for tick_no in range(1, through + 1):
        event = store.db.execute(
            'SELECT command,receipt FROM event WHERE scene=? AND tick=?',
            (source_scene, tick_no)).fetchone()
        if event is None:
            raise Rejected(f'handoff_source_event_missing:{tick_no}')
        command = load_command(event['command'])
        if command.get('tick') != tick_no:
            raise Rejected(f'handoff_source_command_tick:{tick_no}')
        heat_row = store.db.execute(
            "SELECT data FROM heat_entry WHERE scene=? AND tick=? AND kind='heat'",
            (source_scene, tick_no)).fetchone()
        if heat_row is None:
            raise Rejected(f'handoff_source_heat_missing:{tick_no}')
        heat = json.loads(heat_row['data'])
        g = Fraction(heat['G'])
        receipt = json.loads(event['receipt'])
        warm = bool(receipt['entries']['feed']['warm'])
        t_start = Fraction(receipt['before']['reactor']['T'])
        if warm != (t_start >= 1):
            raise Rejected(f'handoff_source_warm_inconsistent:{tick_no}')
        feed = [{'batch': line['batch'], 'kg': wire(line['kg'])}
                for line in command.get('feed', [])]
        ticks.append({
            'tick': tick_no,
            'G': g,
            'warm': warm,
            'T_start': t_start,
            'feed': feed,
        })
        total_g += g
    last_event = store.db.execute(
        'SELECT receipt FROM event WHERE scene=? AND tick=?',
        (source_scene, through)).fetchone()
    last_receipt = json.loads(last_event['receipt'])
    end_t = Fraction(last_receipt['after']['reactor']['T'])
    opening = {
        'S': wire(seed['S']), 'A': wire(seed['A']), 'D': wire(seed['D']),
        'T': wire(seed['T']), 'feed_state': seed['feed_state'],
        'batches': [{'id': bid, 'kg': wire(batch['kg']), 's': wire(batch['s']),
                     'f': wire(batch['f'])}
                    for bid, batch in seed['batches'].items()],
    }
    return {
        'format': 'heat-handoff/1',
        'source_scene': source_scene,
        'source_version': through,
        'T0': seed['T'],
        'end_T': end_t,
        'end_warm': end_t >= 1,
        'total_G': total_g,
        'opening': opening,
        'ticks': ticks,
    }


def build_reactor_seed(spec, target_scene):
    opening = spec['opening']
    return {
        'scene': target_scene,
        'mode': 'reactor',
        'S': opening['S'],
        'A': opening['A'],
        'D': opening['D'],
        'T': opening['T'],
        'feed_state': opening['feed_state'],
        'batches': [dict(batch) for batch in opening['batches']],
    }


def committed_readings(store, scene, limit_tick):
    """Whole-MJ heat readings already recorded on the handoff ticks."""
    rows = store.db.execute(
        "SELECT tick,data FROM heat_entry WHERE scene=? AND kind='heat' AND tick<=? "
        'ORDER BY tick', (scene, limit_tick)).fetchall()
    readings = []
    for row in rows:
        g = Fraction(json.loads(row['data'])['G'])
        if g.denominator != 1:
            raise Rejected(f'handoff_actual_not_integer:tick{row["tick"]}')
        readings.append(g.numerator)
    return readings


# ---------------------------------------------------------------------------
# Issue / query
# ---------------------------------------------------------------------------

def issue(store, *, source_scene, through, target_scene,
          principle=DEFAULT_PRINCIPLE):
    if principle not in PRINCIPLES:
        raise Rejected('invalid_handoff_principle')
    spec = extract_spec(store, source_scene, through)
    plans = enumerate_plans(spec, ())
    if not plans:
        table_plans = enumerate_plans(spec, (), thermal=False)
        reason = 'thermal_adjudication' if table_plans else 'table_conditions'
        raise Rejected(f'handoff_no_feasible_plan:{reason}')
    routes = {name: plan_view(select_plan(plans, name)) for name in PRINCIPLES}
    adopted_plan = select_plan(plans, principle)

    existing = _handoff_row(store, target_scene)
    if existing is not None:
        if (existing['source_scene'], existing['source_version'],
                existing['principle']) != (source_scene, through, principle):
            raise Rejected('handoff_already_issued_conflict')
        return view(store, target_scene)
    target_row = store.db.execute(
        'SELECT mode FROM scenario WHERE scene=?', (target_scene,)).fetchone()
    if target_row is not None:
        raise Rejected('handoff_target_scene_name_taken')

    # No feasible table means we never reach this point: the independent scene
    # is not opened.  Here the solution exists, so create the named reactor
    # ledger from the source opening state and freeze the handoff registry.
    store.load(build_reactor_seed(spec, target_scene))
    ensure_table(store)
    with store.transaction():
        store.db.execute(
            'INSERT INTO handoff(scene,source_scene,source_version,principle,spec,plan) '
            'VALUES (?,?,?,?,?,?)',
            (target_scene, source_scene, through, principle,
             dump(spec), dump(plan_view(adopted_plan))))
    return view(store, target_scene)


def _recommendation(rec, actual_count):
    if rec is None:
        return None
    readings = rec['readings']
    return wire({
        'readings': readings,
        'sum_abs_deviation_mj': rec['deviation_mj'],
        'residual_heat_mj': rec['end_K'],
        'end_temperature': rec['end_T'],
        'pending': [{'tick': index + 1, 'mj': value}
                    for index, value in enumerate(readings)
                    if index >= actual_count],
    })


def table_view(spec, issued_readings):
    return [wire({
        'tick': tick['tick'],
        'G': tick['G'],
        'choices': list(choices_for(tick['G'])),
        'source_warm_start': tick['warm'],
        'feed': tick['feed'],
        'issued_mj': issued_readings[tick['tick'] - 1],
    }) for tick in spec['ticks']]


def view(store, scene):
    row = _handoff_row(store, scene)
    if row is None:
        raise Rejected('unknown_handoff')
    scenario = store.scenario(scene)
    through = row['source_version']
    version = scenario['version']
    spec = restore_spec(json.loads(row['spec']))

    actual_mj = committed_readings(store, scene, through)
    actual = [{'tick': index + 1, 'mj': value}
              for index, value in enumerate(actual_mj)]
    prefix = tuple(actual_mj)
    plans = enumerate_plans(spec, prefix) if len(prefix) <= through else []
    rec = select_plan(plans, row['principle'])
    full_plans = enumerate_plans(spec, ())
    routes = {name: plan_view(select_plan(full_plans, name))
               for name in PRINCIPLES}
    issued = json.loads(row['plan'])
    return wire({
        'handoff': scene,
        'target_scene': scene,
        'source_scene': row['source_scene'],
        'source_version': through,
        'principle': row['principle'],
        'principle_basis': BASIS[row['principle']],
        'status': 'complete' if version >= through else 'active',
        'version': version,
        'through': through,
        'issued_plan': issued,
        'routes': routes,
        'actual': actual,
        'recommendation': _recommendation(rec, len(actual_mj)),
        'feasible_completions': len(plans),
        'table': table_view(spec, issued['readings']),
        'next_tick': version + 1 if version < through else None,
    })


def list_handoffs(store):
    rows = store.db.execute('SELECT scene FROM handoff ORDER BY scene').fetchall()
    return [view(store, row['scene']) for row in rows]


def write_tick_request(store, scene, tick, mj, key, operation_id, out_path):
    """Build a strict reactor step request file.

    Handoff ticks (1..through, while the handoff is active) carry the frozen
    per-tick feed and default to the current recommended reading.  After the
    handoff is complete, later ticks are ordinary independent drills; the
    helper still writes a valid empty-feed request when ``--mj`` is given.
    """
    row = _handoff_row(store, scene)
    if row is None:
        raise Rejected('unknown_handoff')
    scenario = store.scenario(scene)
    through = row['source_version']
    version = scenario['version']
    if type(tick) is not int or tick < 1:
        raise Rejected('handoff_tick_range')
    spec = restore_spec(json.loads(row['spec']))
    if tick <= through:
        if tick != version + 1:
            raise Rejected('handoff_tick_not_next')
        if mj is None:
            current = view(store, scene)
            pending = [item for item in current['recommendation']['pending']
                        if item['tick'] == tick]
            if not pending:
                raise Rejected('handoff_no_recommended_reading')
            mj = pending[0]['mj']
        feed = spec['ticks'][tick - 1]['feed']
    else:
        if version < through:
            raise Rejected('handoff_not_complete')
        if mj is None:
            raise Rejected('handoff_continuation_requires_mj')
        feed = []
    if type(mj) is not int:
        raise Rejected('handoff_reading_must_be_integer')
    request = {
        'scene': scene,
        'tick': tick,
        'key': key or f'handoff-{scene}-t{tick}',
        'operation_id': operation_id or f'handoff-op-{scene}-t{tick}',
        'expected_version': version,
        'feed': [{'batch': item['batch'], 'kg': item['kg']} for item in feed],
        'heat': {'id': f'handoff-heat-{scene}-t{tick}', 'mj': mj},
    }
    Path(out_path).write_text(dump(request), encoding='utf-8')
    return wire({'written': str(out_path), 'request': request})


# ---------------------------------------------------------------------------
# Step gate wired into Store.step
# ---------------------------------------------------------------------------

def guard(store, command):
    """Validate a reactor step against its active handoff before any write.

    Returns silently for scenes without a handoff and for ticks after the
    handoff cutoff (ordinary continuation drills).  Raises Rejected with a
    stable ``handoff_*`` code when the report cannot complete the handoff;
    the surrounding Store transaction rolls back every write.
    """
    row = _handoff_row(store, command['scene'])
    if row is None:
        return
    through = row['source_version']
    scenario = store.scenario(command['scene'])
    version = scenario['version']
    if version >= through:
        return

    spec = restore_spec(json.loads(row['spec']))
    tick = command['tick']
    if tick != version + 1 or tick > through:
        raise Rejected('handoff_tick_out_of_order')

    expected_feed = spec['ticks'][tick - 1]['feed']
    actual_feed = command.get('feed', [])
    if feed_signature(actual_feed) != feed_signature(expected_feed):
        raise Rejected('handoff_feed_mismatch')

    mj = command['heat']['mj']
    if not isinstance(mj, Fraction):
        mj = Fraction(mj)
    if mj.denominator != 1:
        raise Rejected('handoff_reading_not_integer')
    x = mj.numerator
    g = spec['ticks'][tick - 1]['G']
    if x not in choices_for(g):
        raise Rejected('handoff_reading_not_adjacent')

    committed = committed_readings(store, command['scene'], version)
    prefix = tuple(committed) + (x,)
    if len(prefix) != tick:
        raise Rejected('handoff_prefix_gap')

    plans = enumerate_plans(spec, prefix, thermal=True)
    if plans:
        return
    table_plans = enumerate_plans(spec, prefix, thermal=False)
    if table_plans:
        raise Rejected(
            f'handoff_no_completion:thermal_adjudication:'
            f'table_completions={len(table_plans)}')
    raise Rejected('handoff_no_completion:table_conditions')

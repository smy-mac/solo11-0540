"""Wet inventory, acid carryover, and conversion of available U."""
from fractions import Fraction

from .inputs import Rejected


def convert(state, batches, command):
    acid_input = state['A'] + state['D']
    decay = min(2, acid_input)
    clipped = max(0, acid_input - decay - 32)
    acid = acid_input - decay - clipped
    feed_state = state['feed_state']
    if acid >= 4:
        feed_state = 'acid_locked'
    elif acid <= 1:
        feed_state = 'open'

    lines = []
    for item in command['feed']:
        identity, amount = item['batch'], item['kg']
        if identity not in batches:
            raise Rejected(f'unknown_batch:{identity}')
        batch = batches[identity]
        lines.append({**item, 'before_kg': batch['kg'], 's': batch['s'], 'f': batch['f'],
                      'L': amount * batch['s'], 'Q': amount * batch['f']})
    requested = {key: sum(line[key] for line in lines) for key in ('kg', 'L', 'Q')}
    reasons = []
    if any(line['kg'] > line['before_kg'] for line in lines):
        reasons.append('insufficient_inventory')
    for limit, reason in ((requested['kg'] > 12, 'wet_limit'),
                          (requested['L'] > 8, 'load_limit'),
                          (state['S'] + requested['L'] > 40, 'tank_limit'),
                          (feed_state == 'acid_locked', 'acid_locked')):
        if lines and limit:
            reasons.append(reason)
    actual = {key: 0 if reasons else value for key, value in requested.items()}
    for line in lines:
        debit = 0 if reasons else line['kg']
        line.update(debit_kg=debit, after_kg=line['before_kg'] - debit)
        batches[line['batch']]['kg'] = line['after_kg']
    if not lines:
        reasons.append('no_feed')
    warm = state['T'] >= 1
    conversion = min(state['S'] + actual['L'], 4 if warm else 2)
    methane = conversion * (Fraction(3, 4) if warm else Fraction(1, 2))
    raw = dict(id=f"{command['scene']}:raw:{command['tick']}",
               M=methane, C=conversion - methane, V=conversion,
               x=methane / conversion if conversion else None,
               sulfur=conversion, moisture=2 * conversion,
               reactor_version=command['tick'], heat_source=state['heat_source'])
    after = {**state, 'S': state['S'] + actual['L'] - conversion,
             'A': acid, 'D': actual['Q'], 'feed_state': feed_state}
    entry = dict(lines=lines, requested=requested, actual=actual, reasons=reasons,
                 residual_kg=actual['kg'] - actual['L'], acid_decay=decay,
                 acid_clipped=clipped, R=conversion, warm=warm)
    return after, entry, raw

"""Separate medium balances and proportional holder withdrawals."""
from fractions import Fraction

from .inputs import Rejected


MEDIA = {'filter': ('F', 8, 'sulfur'), 'dryer': ('J', 24, 'moisture')}


def prepare(media, command):
    replacements = {}
    for medium, (_, capacity, _) in MEDIA.items():
        state = media[medium]
        key = f'replace_{medium}'
        if key in command:
            if command[key] != state['generation']:
                raise Rejected(f'stale_generation:{medium}')
            replacements[medium] = dict(retired=state['balance'], installed=capacity,
                                        old_generation=state['generation'],
                                        new_generation=state['generation'] + 1)
            state.update(balance=capacity, generation=state['generation'] + 1,
                         status='available')
    return replacements


def split(volume, x):
    methane = volume * x if volume else 0
    return {'M': methane, 'C': volume - methane, 'V': volume}


def receive(holder, media, raw):
    captured, uncaptured = {}, {}
    total = raw['M'] + raw['C']
    for medium, (_, _, impurity) in MEDIA.items():
        state = media[medium]
        load = raw[impurity]
        captured[impurity] = min(state['balance'], load) if total else 0
        uncaptured[impurity] = load - captured[impurity]
        state['balance'] -= captured[impurity]
        state['status'] = 'available' if state['balance'] else 'depleted'
    bypassed = any(uncaptured.values())
    incoming = {'M': raw['M'], 'C': raw['C'], 'V': total}
    empty = split(0, None)
    admitted = empty if bypassed else incoming
    bypass = {**(incoming if bypassed else empty), **uncaptured}
    mixed_methane = holder['M'] + admitted['M']
    mixed_total = holder['M'] + holder['C'] + admitted['V']
    x = Fraction(mixed_methane) / mixed_total if mixed_total else None
    vent = split(max(0, mixed_total - 6), x)
    retained = mixed_total - vent['V']
    observation = {**raw, 'V': total, 'x': Fraction(raw['M']) / total if total else None}
    return dict(raw=observation, captured=captured, admitted=admitted, bypass=bypass,
                vent=vent, retained=retained, x=x, B=max(0, retained - 2),
                reasons=['bypass_impurity'] if bypassed else [])


def withdraw(entry, amount):
    if not 0 <= amount <= entry['B']:
        raise Rejected('withdrawal_exceeds_availability')
    entry['withdrawal'] = split(amount, entry['x'])
    remaining = entry['retained'] - amount
    return {**split(remaining, entry['x']), 'pressure': 100 + 2 * remaining,
            'x': entry['x'] if remaining else None}

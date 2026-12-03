"""Generator eligibility, energy allocation and teaching thermal balance."""
from fractions import Fraction

from .inputs import Rejected


def prepare(state, command):
    operation = command['operation']
    if operation == 'trip':
        if state['status'] != 'ready':
            raise Rejected('trip_requires_ready')
        state.update(status='tripped', generation=state['generation'] + 1)
    elif operation == 'reset':
        if state['status'] != 'tripped':
            raise Rejected('reset_requires_tripped')
        if command['fault_generation'] != state['generation']:
            raise Rejected('stale_generation:chp')
        state['status'] = 'ready'


def settle(state, stock, command, fuel):
    demand = command['demand']
    candidate = min(demand, fuel['B'])
    x = fuel['x']
    lhv = 8 * x if x is not None else None
    reason = None
    if state['status'] == 'tripped':
        reason = 'tripped'
    elif not demand:
        reason = 'no_demand'
    elif candidate < 1:
        reason = 'insufficient_supply'
    elif lhv < 4:
        reason = 'insufficient_heating_value'
    take = 0 if reason else candidate
    energy = take * lhv if take else Fraction(0)
    aux_request = command['aux']
    aux_used = aux_request if stock >= aux_request else 0
    reasons = [reason] if reason else []
    if aux_request > stock:
        reasons.append('insufficient_aux_stock')
    return dict(fuel=fuel, operation=command['operation'], demand=demand,
                candidate=candidate, lhv=lhv, b=take, unmet=demand - take,
                fuel_mj=energy, electric_mj=energy / 4, electric_kwh=5 * energy / 72,
                return_mj=energy / 2, loss_mj=energy / 4, reasons=reasons), dict(
                    requested=aux_request, used=aux_used, before=stock, after=stock - aux_used,
                    reason='insufficient_aux_stock' if aux_request > stock else None)


def heat(temperature, supplied, source):
    stored = 6 * Fraction(temperature)
    loss = min(6, stored + supplied)
    discard = max(0, stored + supplied - loss - 12)
    after = stored + supplied - loss - discard
    return dict(source=source, G=supplied, gap=max(0, 6 - supplied), K=stored, K1=after,
                dissipated=loss, discarded=discard, T1=after / 6)

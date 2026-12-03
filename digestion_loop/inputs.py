"""Strict JSON boundary and canonical exact quantities."""
import json
import re
from fractions import Fraction


class Rejected(ValueError):
    pass


def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise Rejected(f'duplicate_field:{key}')
        result[key] = value
    return result


def unsupported(value):
    raise Rejected(f'invalid_json_number:{value}')


def read(path):
    with open(path, encoding='utf-8') as stream:
        return json.load(stream, object_pairs_hook=pairs, parse_float=unsupported,
                         parse_constant=unsupported)


def wire(value):
    if isinstance(value, Fraction):
        return value.numerator if value.denominator == 1 else str(value)
    if isinstance(value, dict):
        return {key: wire(item) for key, item in value.items()}
    if isinstance(value, list):
        return [wire(item) for item in value]
    return value


def dump(value):
    return json.dumps(wire(value), ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def fields(value, required=(), optional=()):
    if not isinstance(value, dict):
        raise Rejected('expected_object')
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    if missing or extra:
        raise Rejected(f'fields:missing={sorted(missing)},unknown={sorted(extra)}')
    return value


def name(value):
    if not isinstance(value, str) or not value.strip():
        raise Rejected('invalid_identity')
    return value


def integer(value, low=0, high=10000):
    if type(value) is not int or not low <= value <= high:
        raise Rejected('integer_out_of_range')
    return value


def quantity(value, maximum=1000000):
    if type(value) is int:
        result = Fraction(value)
    elif isinstance(value, str) and len(value) <= 32 and re.fullmatch(
        r'(?:0|[1-9][0-9]*)(?:\.[0-9]{1,3}|/[1-9][0-9]*)?', value
    ):
        if '/' in value and any(int(part) > 1000000 for part in value.split('/')):
            raise Rejected('fraction_component_out_of_range')
        result = Fraction(value)
    else:
        raise Rejected('invalid_quantity')
    if not 0 <= result <= maximum:
        raise Rejected('quantity_out_of_range')
    return result


def ratio(total, value):
    if not total and value is None:
        return None
    if not total:
        raise Rejected('zero_gas_ratio_must_be_null')
    return quantity(value, 1)


MODES = ('reactor', 'gas', 'chp', 'run')
SEED_FIELDS = {
    'reactor': ('S', 'A', 'D', 'T', 'feed_state', 'batches'),
    'gas': ('F', 'J', 'V', 'x', 'filter_generation', 'dryer_generation'),
    'chp': ('T', 'aux_stock', 'chp_state', 'fault_generation'),
}


def seed(data):
    fields(data, ('scene', 'mode'), sum(SEED_FIELDS.values(), ()))
    mode = name(data['mode'])
    if mode not in MODES:
        raise Rejected('invalid_mode')
    allowed = sum(SEED_FIELDS.values(), ()) if mode == 'run' else SEED_FIELDS[mode]
    fields(data, ('scene', 'mode'), allowed)
    result = {'scene': name(data['scene']), 'mode': mode}
    ranges = {'S': (0, 40), 'A': (0, 32), 'D': (0, 8), 'T': (2, 2),
              'F': (8, 8), 'J': (24, 24), 'V': (0, 6), 'aux_stock': (0, 6)}
    for key, (default, maximum) in ranges.items():
        if key in allowed:
            result[key] = quantity(data.get(key, default), maximum)
    if 'V' in allowed:
        if result['V'] and 'x' not in data:
            raise Rejected('initial_gas_ratio_required')
        result['x'] = ratio(result['V'], data.get('x'))
    for key, options in {'feed_state': ('open', 'acid_locked'),
                         'chp_state': ('ready', 'tripped')}.items():
        if key in allowed:
            result[key] = data.get(key, options[0])
            if result[key] not in options:
                raise Rejected(f'invalid_{key}')
    for key, default in {'filter_generation': 1, 'dryer_generation': 1,
                         'fault_generation': 0}.items():
        if key in allowed:
            result[key] = integer(data.get(key, default), default, 1000000)
    if 'batches' in allowed:
        batches = data.get('batches', [])
        if not isinstance(batches, list):
            raise Rejected('expected_batches_array')
        result['batches'] = {}
        for batch in batches:
            fields(batch, ('id', 'kg', 's', 'f'))
            key = name(batch['id'])
            if key in result['batches']:
                raise Rejected('duplicate_batch')
            kg = quantity(batch['kg'], 1000)
            s = quantity(batch['s'], 1)
            result['batches'][key] = {'kg': kg, 's': s, 'f': quantity(batch['f'], s)}
    return result


REQUEST_FIELDS = {
    'reactor': ('feed', 'heat'),
    'gas': ('raw', 'request', 'replace_filter', 'replace_dryer'),
    'chp': ('fuel', 'demand', 'operation', 'fault_generation', 'aux'),
    'run': ('feed', 'replace_filter', 'replace_dryer', 'demand', 'operation',
            'fault_generation', 'aux'),
}


def request(mode, data):
    required = ('scene', 'tick', 'key', 'operation_id', 'expected_version')
    fields(data, required, REQUEST_FIELDS[mode])
    result = {key: name(data[key]) for key in ('scene', 'key', 'operation_id')}
    result.update(tick=integer(data['tick'], 1), expected_version=integer(data['expected_version']))
    if mode in ('reactor', 'run'):
        feed = data.get('feed', [])
        if not isinstance(feed, list):
            raise Rejected('expected_feed_array')
        result['feed'] = []
        seen = set()
        for line in feed:
            fields(line, ('batch', 'kg'))
            batch = name(line['batch'])
            kg = quantity(line['kg'])
            if not kg or batch in seen:
                raise Rejected('duplicate_batch_or_zero_feed')
            seen.add(batch)
            result['feed'].append({'batch': batch, 'kg': kg})
        result['feed'].sort(key=lambda line: line['batch'])
    if mode == 'reactor':
        heat = data.get('heat')
        fields(heat, ('id', 'mj'))
        result['heat'] = {'id': name(heat['id']), 'mj': quantity(heat['mj'], 22)}
    if mode == 'gas':
        raw = data.get('raw')
        fields(raw, ('id', 'M', 'C', 'sulfur', 'moisture'))
        raw = {**{key: quantity(raw[key], 20 if key in ('M', 'C') else 100)
                  for key in ('M', 'C', 'sulfur', 'moisture')}, 'id': name(raw['id'])}
        total = raw['M'] + raw['C']
        if total > 20 or (not total and (raw['sulfur'] or raw['moisture'])):
            raise Rejected('invalid_raw_gas_load')
        result.update(raw=raw, request=quantity(data.get('request', 4), 4))
    if mode in ('gas', 'run'):
        for key in ('replace_filter', 'replace_dryer'):
            if key in data:
                result[key] = integer(data[key], 1, 1010000)
    if mode == 'chp':
        fuel = data.get('fuel')
        fields(fuel, ('id', 'B', 'x'))
        available = quantity(fuel['B'], 4)
        result['fuel'] = {'id': name(fuel['id']), 'B': available, 'x': ratio(available, fuel['x'])}
    if mode in ('run', 'chp'):
        operation = data.get('operation', 'hold')
        if operation not in ('hold', 'trip', 'reset'):
            raise Rejected('invalid_chp_operation')
        if (operation == 'reset') != ('fault_generation' in data):
            raise Rejected('reset_requires_fault_generation')
        if operation == 'reset':
            result['fault_generation'] = integer(data['fault_generation'], 0, 1010000)
        aux = quantity(data.get('aux', 0), 6)
        if aux not in (0, 6):
            raise Rejected('invalid_aux_request')
        result.update(operation=operation, demand=quantity(data.get('demand', 4), 4), aux=aux)
    return result

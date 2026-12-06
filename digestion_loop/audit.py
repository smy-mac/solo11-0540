"""Replay committed commands and verify each physical balance."""
import hashlib
import json
from copy import deepcopy

from . import inputs, model
from .inputs import Rejected, dump, wire
from .store import difference, load_command, load_seed

# Envelope fields that identify the account/request but do not affect the
# material-and-energy settlement.  The scene is only baked into the raw
# packet number and the receipt identity, which each account re-checks
# against its own ledger after a shared computation.
IDENTITY_KEYS = ('scene', 'key', 'operation_id', 'expected_version')
BATCH_PRINCIPLE = 'wave-signature-share:v1'
BATCH_QUOTA_MAX = 100000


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


# ---------------------------------------------------------------------------
# Optional batch joint audit: a quota-bounded, signature-shared replay.
#
# The shift principle implemented here is "wave-signature-share":
#   * ticks are handled in wave order (tick 1, then tick 2, ...), so every
#     account sharing a tick has already been verified through tick-1;
#   * within a wave, pending ticks whose exact pre-tick state (wire form,
#     Fractions included) and settlement-affecting request fields are equal
#     form one signature group; each group costs exactly one joint
#     model.advance recomputation and its physical result is reused by every
#     member, who then independently checks its own packet identity, entries,
#     snapshot and receipt;
#   * group ordering is a content rule (more member accounts first, then the
#     signature key), never the caller's list order;
#   * when the quota is spent, unprocessed ticks are marked pending; already
#     computed group results are still applied to every member of the group.
# The whole batch runs inside one read-only transaction / ledger view.
# ---------------------------------------------------------------------------


class _Account:
    def __init__(self, item, row, cutoff):
        self.scene = item['scene']
        self.cutoff = cutoff
        self.row = row
        self.mode = row['mode']
        self.state = None
        self.through = 0
        self.failure = None
        self.audited = []


def parse_batch_plan(plan):
    """Validate the ``{"quota": int, "items": [{scene, version?}]}`` plan."""
    inputs.fields(plan, ('quota', 'items'), ())
    quota = inputs.integer(plan['quota'], 0, BATCH_QUOTA_MAX)
    raw_items = plan['items']
    if not isinstance(raw_items, list) or not raw_items:
        raise Rejected('batch_items_required')
    items, seen = [], set()
    for raw in raw_items:
        inputs.fields(raw, ('scene',), ('version',))
        scene = inputs.name(raw['scene'])
        if scene in seen:
            raise Rejected(f'batch_duplicate_scene:{scene}')
        seen.add(scene)
        version = None
        if 'version' in raw:
            version = inputs.integer(raw['version'], 0, 10000)
        items.append({'scene': scene, 'version': version})
    return {'quota': quota, 'items': items}


def _open_account(store, item):
    scene = item['scene']
    row = store.scenario(scene)
    if row['mode'] != 'run':
        raise Rejected(f'batch_requires_run_mode:{scene}')
    cutoff = row['version'] if item['version'] is None else store.resolve_version(
        row, item['version'])
    account = _Account(item, row, cutoff)
    try:
        seed = load_seed(row['seed'])
        field = difference({'scene': scene, 'mode': row['mode']},
                          {key: seed[key] for key in ('scene', 'mode')}, 'seed')
        if field:
            account.failure = {'tick': 0, 'field': field}
            return account
        state = model.initial(seed)
        field = difference(wire(state), store.snapshot(scene, 0), 'snapshot')
        if field:
            account.failure = {'tick': 0, 'field': field}
            return account
        account.state = state
    except (ValueError, TypeError, KeyError, ZeroDivisionError):
        account.failure = {'tick': 0, 'field': 'seed'}
    return account


def _signature(account, command):
    state_sig = dump(account.state)
    request_sig = dump({key: value for key, value in command.items()
                        if key not in IDENTITY_KEYS})
    digest = hashlib.sha256((state_sig + '|' + request_sig).encode('utf-8')).hexdigest()[:12]
    return state_sig, request_sig, digest


def _bind_identity(entries, scene, tick):
    """Rebind scene-derived identity fields to one account's own packet.

    The shared computation is scene-neutral in every settlement quantity;
    only the raw packet number (and the CHP fuel reference to it) embeds the
    producing scene.  Rebinding lets each account compare the shared physical
    result against its own ledger under its own identity.
    """
    bound = deepcopy(entries)
    packet_id = f'{scene}:raw:{tick}'
    raw = bound.get('raw')
    if isinstance(raw, dict) and 'id' in raw:
        raw['id'] = packet_id
        if 'reactor_version' in raw:
            raw['reactor_version'] = tick
    # gas.receive embeds an enriched copy of the raw packet observation,
    # and the CHP fuel reference points at that same packet number.
    gas = bound.get('gas')
    if isinstance(gas, dict) and isinstance(gas.get('raw'), dict):
        gas['raw']['id'] = packet_id
        if 'reactor_version' in gas['raw']:
            gas['raw']['reactor_version'] = tick
    chp = bound.get('chp')
    if isinstance(chp, dict) and isinstance(chp.get('fuel'), dict):
        chp['fuel']['id'] = packet_id
    return bound


def _verify_tick(store, account, tick, event, command, after, entries):
    """Run the same per-tick checks as ``check`` for one account.

    ``after``/``entries`` are the shared group computation; identity-bound
    entries are built for this account before ledger/receipt comparison.
    Returns a failure dict or ``None``.
    """
    stage = 'event'
    try:
        for key, balanced in balance_checks(account.state, after, entries):
            if not balanced:
                return {'tick': tick, 'field': f'balance.{key}'}
        bound = _bind_identity(entries, account.scene, tick)
        stage = 'ledger'
        field = difference(wire(bound), store.ledger(account.scene, tick), stage)
        if field:
            return {'tick': tick, 'field': field}
        stage = 'snapshot'
        field = difference(wire(after), store.snapshot(account.scene, tick), stage)
        if field:
            return {'tick': tick, 'field': field}
        stage = 'receipt'
        receipt = store.receipt(account.mode, command, account.state, after, bound)
        field = difference(wire(receipt), json.loads(event['receipt']), stage)
        if field:
            return {'tick': tick, 'field': field}
    except (ValueError, TypeError, KeyError, ZeroDivisionError):
        return {'tick': tick, 'field': stage}
    if tick == account.cutoff and tick == account.row['version']:
        for table, column in (('event', 'tick'), ('snapshot', 'version')):
            extra = store.db.execute(
                f'SELECT MIN({column}) FROM {table} WHERE scene=? AND {column}>?',
                (account.scene, tick)).fetchone()[0]
            if extra is not None:
                return {'tick': extra, 'field': f'{table}.{column}'}
        field = difference(wire(after),
                           store.materialized(account.scene, account.mode, exact=False),
                           'materialized')
        if field:
            return {'tick': tick, 'field': field}
    return None


def _allocation_note(quota, decisions, scene_reports):
    lines = [
        f'办理原则 {BATCH_PRINCIPLE}：按拍层（第1拍、第2拍……）逐拍办理；同一拍内，'
        '拍前完整精确状态与影响结算的规范化请求完全相同的账合并为一个合算组，'
        '每组只做一次单拍联合复算，组内各账共用物料与能量结果后，仍按本账身份'
        '核对原气包号及其引用、分录、快照和回执。组的先后按组内账数降序、'
        '签名键升序的内容规则确定，不以名单顺序代替原则，也不因请求相同而直接签字。',
        f'本批额度 {quota} 次，实际联合复算 {len(decisions)} 次。',
    ]
    for decision in decisions:
        sharing = '同签合算' if len(decision['members']) > 1 else '单账复算'
        lines.append(
            f"第 {decision['seq']} 次复算用于 {decision['group']}（第 {decision['tick']} 拍，"
            f"成员 {', '.join(decision['members'])}，{sharing}，签名 {decision['signature']}）；"
            f'用后额度剩余 {decision["quota_remaining_after"]}。')
    for report in scene_reports:
        if report['status'] == 'handed_over':
            lines.append(
                f"{report['scene']} 已按本账身份核至截止版本 {report['cutoff']}，"
                '分录、快照、回执及余额全部相符，准予交班。')
        elif report['status'] == 'pending_quota':
            lines.append(
                f"{report['scene']} 已核至第 {report['through']} 拍，"
                f"第 {report['next_tick']} 拍因额度用尽标待核，不能交班。")
        else:
            failure = report['failure'] or {}
            lines.append(
                f"{report['scene']} 在第 {failure.get('tick')} 拍字段 "
                f"{failure.get('field')} 发现首个不符，停止该账后续核对，不能交班；"
                '同组其他账的共用计算不受影响。')
    return '\n'.join(lines)


def batch_check(store, plan):
    """Audit a group of run-mode scenes with a shared recomputation quota.

    ``plan`` is the validated-shaped mapping from :func:`parse_batch_plan`.
    All reads happen inside one read-only transaction on ``store``.  The
    returned report is a plain JSON-safe dict; it never writes to the ledger.
    """
    plan = parse_batch_plan(plan)
    quota = plan['quota']
    with store.transaction(write=False):
        accounts = [_open_account(store, item) for item in plan['items']]
        max_cutoff = max(account.cutoff for account in accounts)

        groups_log = []
        decisions = []
        computations = 0
        quota_stopped = False

        for tick in range(1, max_cutoff + 1):
            candidates = [account for account in accounts
                          if account.failure is None
                          and account.through == tick - 1
                          and account.cutoff >= tick]
            if not candidates:
                continue

            # Form signature groups from each account's verified pre-tick
            # state and its own persisted command envelope.
            signature_groups = {}
            for account in candidates:
                event = store.db.execute(
                    'SELECT * FROM event WHERE scene=? AND tick=?',
                    (account.scene, tick)).fetchone()
                if event is None:
                    account.failure = {'tick': tick, 'field': 'event.tick'}
                    continue
                try:
                    command = load_command(event['command'])
                except (ValueError, TypeError, KeyError):
                    account.failure = {'tick': tick, 'field': 'event'}
                    continue
                expected_header = dict(
                    scene=account.scene, tick=tick, expected_version=tick - 1,
                    key=event['request_key'], operation_id=event['operation_id'])
                field = difference(
                    expected_header,
                    {key: command.get(key) for key in expected_header}, 'event')
                if field:
                    account.failure = {'tick': tick, 'field': field}
                    continue
                state_sig, request_sig, digest = _signature(account, command)
                signature_groups.setdefault((state_sig, request_sig, digest), []).append(
                    (account, event, command))

            # Content-defined priority: bigger sharing groups first, then a
            # stable signature ordering.  The caller's list order is never
            # used for allocation.
            ordered = sorted(
                signature_groups.items(),
                key=lambda item: (-len(item[1]), item[0][0] + item[0][1]))

            for signature, members in ordered:
                member_accounts = [member[0] for member in members]
                ordered_members = sorted(members, key=lambda member: member[0].scene)
                member_scenes = [account.scene for account, _, _ in ordered_members]

                if computations >= quota:
                    # Quota cap reached: leave every not-yet-run group at
                    # this wave marked pending via its scene report.  Results
                    # of groups already run were applied to all their members.
                    quota_stopped = True
                    break

                representative = ordered_members[0]
                rep_account, _, rep_command = representative
                try:
                    after, entries = model.advance(rep_account.state, rep_command)
                except (ValueError, TypeError, KeyError, ZeroDivisionError):
                    for account, _, _ in members:
                        account.failure = {'tick': tick, 'field': 'event'}
                    computations += 1
                    continue

                computations += 1
                group_id = f'g{computations}'
                digest = signature[2]
                group_record = {
                    'id': group_id,
                    'tick': tick,
                    'members': member_scenes,
                    'shared': len(member_scenes) > 1,
                    'signature': digest,
                }
                groups_log.append(group_record)
                decisions.append({
                    'seq': computations,
                    'group': group_id,
                    'tick': tick,
                    'members': member_scenes,
                    'cost': 1,
                    'signature': digest,
                    'basis': 'identical_verified_pre_state_and_settlement_request',
                    'quota_remaining_after': quota - computations,
                })

                for account, event, command in ordered_members:
                    failure = _verify_tick(
                        store, account, tick, event, command, after, entries)
                    if failure is not None:
                        account.failure = failure
                        continue
                    # The shared result equals this account's own replay:
                    # every checked field matched its committed snapshot.
                    account.state = after
                    account.through = tick
                    account.audited.append({
                        'tick': tick,
                        'group': group_id,
                        'shared': len(member_scenes) > 1,
                        'shared_with': [scene for scene in member_scenes
                                        if scene != account.scene],
                    })

            if quota_stopped:
                break

        scene_reports = []
        for account in accounts:
            if account.failure is not None:
                status, handover, reason = 'mismatch', False, 'verification_mismatch'
                next_tick = None
            elif account.through == account.cutoff:
                status, handover, reason = 'handed_over', True, 'cutoff_fully_verified'
                next_tick = None
            else:
                status, handover, reason = 'pending_quota', False, 'quota_exhausted'
                next_tick = account.through + 1
            scene_reports.append({
                'scene': account.scene,
                'mode': account.mode,
                'cutoff': account.cutoff,
                'through': account.through,
                'handover': handover,
                'status': status,
                'reason': reason,
                'failure': account.failure,
                'next_tick': next_tick,
                'audited': account.audited,
            })

        report = {
            'ok': all(report_row['status'] != 'mismatch' for report_row in scene_reports),
            'batch': True,
            'principle': BATCH_PRINCIPLE,
            'quota': quota,
            'computations': computations,
            'quota_remaining': max(0, quota - computations),
            'handover_count': sum(row['handover'] for row in scene_reports),
            'pending_count': sum(row['status'] == 'pending_quota' for row in scene_reports),
            'mismatch_count': sum(row['status'] == 'mismatch' for row in scene_reports),
            'groups': groups_log,
            'decisions': decisions,
            'scenes': scene_reports,
        }
        report['allocation_note'] = _allocation_note(quota, decisions, scene_reports)
        return report

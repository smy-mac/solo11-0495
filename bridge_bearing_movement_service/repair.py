"""Physical support transfers, crew responsibility and acceptance."""
from .config import integer, rules, support_state, text
from .observe import evaluate
from .storage import Reject, require
from .traffic import receipt


BEARING_STEPS = ('lift', 'remove', 'install', 'unload', 'lower', 'release')


def open_order(v, p):
    r = rules(v, p['at'])
    device = r['devices'].get(p['device'])
    require(device is not None, 'NOT_REGISTERED', '维修设备未登记')
    require(not any(o['device'] == p['device'] and o['status'] != 'accepted'
                    for o in v.all('repair').values()), 'DEVICE_ORDER', '设备已有未结工单')
    steps = list(BEARING_STEPS if device['type'] == 'bearing' else ('service-joint',))
    order = v.new('repair', text(p['order']), p['at'], {
        'device': p['device'], 'type': device['type'], 'spans': device['spans'], 'seat': device.get('seat'),
        'crew': text(p['crew']), 'status': 'pending', 'required': steps, 'steps': [], 'workers': [p['crew']],
        'temporary': [], 'part': None, 'revision': 1, 'rule': r['id'],
    })
    return {'id': order['id'], 'after': order, 'evidence': [r['id']]}


def check_order(v, p):
    order = v.get('repair', p['order'])
    require(p['at'] >= order['at'], 'STALE_ACTION', '动作时刻早于工单最新记录')
    r = rules(v, p['at'])
    device = r['devices'].get(order['device'])
    require(device is not None and all(device.get(key) == order[key] for key in ('type', 'spans', 'seat')),
            'REPAIR_TOPOLOGY', '当前拓扑与工单安装位置或范围不符')
    return order, r, device


def crew(order, p):
    require(text(p['operator']) == order['crew'], 'CREW', '操作者不是当前责任工班', crew=order['crew'])


def save(v, order, at):
    order['revision'] += 1
    return v.put('repair', order['id'], at, order)


def accept_part(v, p):
    order, r, device = check_order(v, p)
    crew(order, p)
    part = text(p['part'])
    require(order['type'] == 'bearing' and order['status'] in ('pending', 'working', 'paused')
            and not any(s['action'] == 'install' for s in order['steps']), 'PART_STATE', '当前工单不可收件')
    require(all(text(p[key]) == device[key] for key in ('series', 'interface', 'generation')),
            'PART_MISMATCH', '替件系列、座位接口或配对代次不兼容', id=order['id'],
            evidence={'rule': r['id'], 'seat': device['seat']})
    item = v.get('part', part, required=False)
    require(item is None, 'PART_CLAIMED', '实物已被其他收件或安装记录占用')
    token = receipt(v, p, 'accept-part', 'repair')
    if order['part']:
        previous = v.get('part', order['part'])
        v.put('part', previous['id'], p['at'], {**previous, 'status': 'superseded'})
    v.new('part', part, p['at'], {**p, 'status': 'qualified', 'seat': device['seat'], 'device': order['device']})
    prior = order['part']
    order['part'] = part
    save(v, order, p['at'])
    return {'id': order['id'], 'before': prior, 'after': part, 'evidence': [token, r['id']]}


def impacted(r, order):
    return {lane for lane, spec in r['lanes'].items() if order['device'] in spec['devices']}


def physical_clock(v, order, at):
    for span in order['spans']:
        state = v.get('physical_clock', span, required=False)
        require(state is None or state['at'] <= at, 'STALE_SUPPORT', '动作会倒置已确认的桥跨物理状态', span=span)
        v.put('physical_clock', span, at, {'receipt': v.request})


def old_installation(v, order, at):
    return v.get('installation', order['device'], at, required=False) or {
        'part': f'original:{order["device"]}', 'seat': order['seat']}


def transfer(v, p, action, order, r):
    span = order['spans'][0]
    state = support_state(v, r, span)
    shares, occupied = dict(state['shares']), dict(state['occupied'])
    spec = r['spans'][span]['supports']
    if action == 'release':
        point = p['point']
        require(occupied.get(point) == order['id'] and shares[point] == 0,
                'RELEASE_PENDING', '仅本工单份额归零的临时支点可解除')
        del occupied[point]
    else:
        source, target = p['from'], p['to']
        amount = integer(p['amount'], 0 if action == 'lower' else 1)
        require(source in shares and target in shares and source != target,
                'SUPPORT_POINT', '转出和转入必须是同跨不同支点')
        if action == 'lift':
            require(spec[target]['temporary'], 'LIFT_POINT', '顶升须转入临时支点')
        elif action == 'unload':
            require(occupied.get(source) == order['id'], 'UNLOAD_POINT', '卸载须从本单临时支点转出')
        elif action == 'lower':
            unloading = next((s for s in reversed(order['steps']) if s['action'] == 'unload'), None)
            require(unloading and p['unload_receipt'] == unloading['receipt']
                    and unloading['at'] <= p['at'] and p['position'] == target
                    and target == order['seat'] and not spec[target]['temporary']
                    and (amount > 0 or shares[target] > 0),
                    'LOWER_WITNESS', '回落须引用卸载见证并确认实际座位')
        for point in (source, target):
            require(occupied.get(point) in (None, order['id']), 'SUPPORT_OCCUPIED', '临时支点属于其他工单')
        if action in ('unload', 'lower') and amount:
            lanes = {lane for lane, cfg in r['lanes'].items() if cfg['span'] == span
                     and {source, target} & set(cfg['supports'])}
            blocking = [trip['id'] for trip in v.all('trip').values()
                        if trip['status'] == 'in_bridge' and lanes & set(trip['route'])]
            require(not blocking, 'VEHICLE_ON_BRIDGE', '等待相关车辆完全离桥', evidence=blocking)
        require(shares[source] >= amount and shares[target] + amount <= spec[target]['capacity'],
                'SUPPORT_CAPACITY', '支点转出份额不足或转入额度不足', evidence=shares)
        for name, device in r['devices'].items():
            if device.get('seat') == target and device['spans'] == [span]:
                mounted = v.get('installation', name, required=False)
                require(mounted is None or mounted['part'] is not None,
                        'EMPTY_SEAT', '未装入实物的座位不能承托')
        shares[source] -= amount
        shares[target] += amount
        if spec[target]['temporary'] and amount:
            occupied[target] = order['id']
            if target not in order['temporary']:
                order['temporary'].append(target)
    require(sum(shares.values()) == r['spans'][span]['total'], 'SUPPORT_TOTAL', '桥跨份额不守恒')
    return v.put('support', span, p['at'], {'shares': shares, 'occupied': occupied, 'receipt': p['receipt']})


def step(v, p):
    order, r, device = check_order(v, p)
    crew(order, p)
    action, at = p['action'], p['at']
    before = order['status']
    done = {s['action'] for s in order['steps']}
    require(before in ('pending', 'working'), 'REPAIR_STATE', '当前状态不能继续工序')
    state = None
    if action == 'pause':
        require(before == 'working', 'REPAIR_STATE', '仅施工中可暂停')
        text(p['reason'])
        order['status'] = 'paused'
    elif action == 'begin':
        require(before == 'pending' and order['type'] == 'joint', 'REPAIR_STATE', '仅待开工的伸缩装置工单可单独登记开工')
        physical_clock(v, order, at)
        order['status'] = 'working'
    else:
        require(action in order['required'], 'REPAIR_STEP', '工单不适用此工序')
        physical_clock(v, order, at)
        index = order['required'].index(action)
        require(set(order['required'][:index]) <= done, 'STEP_ORDER', '前置物理工序尚未完成')
        require(not (done & set(order['required'][index + 1:])), 'STEP_ORDER', '已有后续回执')
        require(action not in done or action in ('lift', 'unload', 'lower', 'release'),
                'STEP_DONE', '该实物工序已确认')
        if action in ('lift', 'unload', 'lower', 'release'):
            state = transfer(v, p, action, order, r)
        elif action in ('remove', 'install'):
            span = order['spans'][0]
            shares = support_state(v, r, span)['shares']
            require(shares[order['seat']] == 0, 'SEAT_LOADED', '须先确认旧座位份额为零', evidence=shares)
            if action == 'remove':
                installed = old_installation(v, order, at)
                require(installed['part'] is not None and p['part'] == installed['part'], 'INSTALLED_PART', '拆除件与安装记录不符')
                if v.get('part', p['part'], required=False):
                    old = v.get('part', p['part'])
                    v.put('part', p['part'], at, {**old, 'status': 'removed'})
                v.put('installation', order['device'], at, {'part': None, 'removed': p['part'], 'receipt': p['receipt']})
            else:
                part = v.get('part', p['part'])
                require(part['status'] == 'qualified' and part['order'] == order['id']
                        and order['part'] == p['part'] and part['seat'] == device['seat']
                        and all(part[k] == device[k] for k in ('series', 'interface', 'generation')),
                        'PART_NOT_QUALIFIED', '替件未获得本工单当前座位资格')
                require(old_installation(v, order, at)['part'] is None, 'INSTALLED_PART', '座位已有实物')
                v.put('part', part['id'], at, {**part, 'status': 'installed'})
                v.put('installation', order['device'], at, {'part': part['id'], 'seat': order['seat'], 'receipt': p['receipt']})
        elif action == 'service-joint':
            require(sorted(p['spans']) == sorted(order['spans']), 'JOINT_SCOPE', '装置见证须覆盖全部关联桥跨')
            text(p['work'])
        order['status'] = 'working'
    token = receipt(v, p, action, 'repair')
    order['steps'].append({'action': action, 'receipt': token, 'at': at, 'operator': p['operator'], 'rule': r['id']})
    save(v, order, at)
    return {'id': order['id'], 'before': before, 'after': order['status'], 'evidence': [token, r['id']],
            'support': state, 'revision': order['revision']}


def snapshot(v, r, order, at=None):
    states = {span: support_state(v, r, span, at) for span in order['spans']}
    lanes = impacted(r, order)
    lanes.update(lane for lane, cfg in r['lanes'].items() if cfg['span'] in states
                 and set(cfg['supports']) & set(states[cfg['span']]['occupied']))
    traffic = [t for t in v.all('trip', at).values() if set(t['route']) & lanes]
    done = {s['action'] for s in order['steps']}
    return {'revision': order['revision'], 'support': states, 'lanes': sorted(lanes),
            'unfinished': [s for s in order['required'] if s not in done], 'qualified_part': order['part'],
            'reserved': [t['id'] for t in traffic if t['status'] == 'reserved' and (at is None or t['end'] > at)],
            'in_bridge': [t['id'] for t in traffic if t['status'] == 'in_bridge']}


def handover(v, p):
    order, r, _ = check_order(v, p)
    incoming = text(p['operator'])
    require(order['status'] == 'paused' and incoming != order['crew'], 'HANDOVER_STATE', '接班组只能签收已暂停的工单')
    observed = snapshot(v, r, order)
    require(p['snapshot'] == observed, 'HANDOVER_REVISION', '交接快照已变化，须重新查询签收', evidence=observed)
    token = receipt(v, p, 'handover', 'repair')
    old = order['crew']
    v.new('handover', token, p['at'], {**observed, 'order': order['id'], 'from': old, 'to': incoming})
    order['crew'] = incoming
    order['workers'].append(incoming)
    order['status'] = 'working'
    save(v, order, p['at'])
    return {'id': order['id'], 'before': {'crew': old, 'status': 'paused'},
            'after': {'crew': incoming, 'status': 'working'}, 'evidence': [token], 'snapshot': observed}


def acceptance_proof(v, order, at):
    done = [s for s in order['steps'] if s['action'] in order['required']]
    require(set(order['required']) <= {s['action'] for s in done}, 'INCOMPLETE_STEPS', '缺少必需实物动作回执')
    r = rules(v, at)
    for span in order['spans']:
        state = support_state(v, r, span, at)
        require(order['id'] not in state['occupied'].values(), 'TEMPORARY_OCCUPIED', '本工单临时支点尚未实际解除')
        if order['type'] == 'bearing':
            require(order['seat'] in state['shares'] and state['shares'][order['seat']] > 0,
                    'LOWER_PENDING', '目标座位尚未恢复承托')
            require(old_installation(v, order, at)['part'] == order['part'],
                    'INSTALLED_PART', '当前实物与本单安装回执不符')
    decision = evaluate(v, at)
    device = decision['devices'].get(order['device'])
    final = done[-1]
    require(device and device['status'] == 'within'
            and all(p['captured'] > final['at'] for p in device['points']),
            'POST_WORK_OBSERVATION', '目标设备缺少实物动作完成后的可信观测', evidence=device)
    require(not (set(device['isolation']) - {order['id']}), 'OTHER_ISOLATION', '同设备仍有其他工单隔离')
    return {'rule': r['id'], 'interval': decision['interval'], 'observations': device['points'],
            'steps': [s['receipt'] for s in done]}


def finish(v, p, action):
    order, _, _ = check_order(v, p)
    before = order['status']
    if action == 'submit':
        crew(order, p)
        require(before in ('working', 'needs_review'), 'REPAIR_STATE', '当前工单不可形成待验收结论')
        status = 'awaiting_acceptance'
    else:
        require(before == 'awaiting_acceptance', 'REPAIR_STATE', '缺少有效的待验收结论')
        require(text(p['operator']) not in order['workers'], 'REVIEWER', '复核员须独立于施工责任工班')
        status = 'accepted'
    proof = acceptance_proof(v, order, p['at'])
    token = receipt(v, p, action, 'repair')
    v.new('acceptance', token, p['at'], {'order': order['id'], 'status': status,
                                        'evidence': proof, 'prior': order.get('conclusion')})
    order.update(status=status, conclusion=token)
    save(v, order, p['at'])
    return {'id': order['id'], 'before': before, 'after': status, 'receipt': token, 'evidence': proof}


def refresh(v, at, devices):
    for order in v.all('repair').values():
        if order['status'] != 'awaiting_acceptance' or order['device'] not in devices:
            continue
        effective = max(at, order['at'])
        try:
            acceptance_proof(v, order, effective)
        except Reject as error:
            token = f'{v.seq}:{order["id"]}:withdrawn'
            v.new('acceptance', token, effective, {'order': order['id'], 'status': 'withdrawn',
                                                  'prior': order['conclusion'], 'evidence': error.result})
            order.update(status='needs_review', conclusion=token)
            save(v, order, effective)

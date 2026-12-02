"""Immutable topology and synthetic rule packages."""
from .storage import InputError, require


def integer(value, minimum=None):
    if type(value) is not int or (minimum is not None and value < minimum):
        raise InputError(f'需要整数，最小值为 {minimum}：{value}')
    return value


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise InputError('需要非空字符串')
    return value


def inside(start, end, point):
    return start <= point < end


def overlaps(a, b, c, d):
    return a < d and c < b


def validate(p):
    text(p['bridge'])
    if p['start'] >= p['end'] or not p['spans'] or not p['zones']:
        raise InputError('版本区间、桥跨或温区为空')
    integer(p['max_age'], 1)
    for i, zone in enumerate(p['zones']):
        lo, hi, low, high = map(integer, zone)
        if lo >= hi or low > high or any(overlaps(lo, hi, z[0], z[1]) for z in p['zones'][:i]):
            raise InputError('温区重叠或区间无效')
    for span, spec in p['spans'].items():
        text(span)
        total = integer(spec['total'], 1)
        if sum(integer(s['initial'], 0) for s in spec['supports'].values()) != total:
            raise InputError('初始份额与桥跨总量不符')
        for point, support in spec['supports'].items():
            text(point)
            if (type(support['temporary']) is not bool or
                    support['initial'] > integer(support['capacity'], 0) or
                    (support['temporary'] and support['initial'])):
                raise InputError('初始支点额度无效')
            bands = support['traffic']
            thresholds = [integer(b[0], 0) for b in bands]
            if not thresholds or thresholds[0] != 0 or thresholds != sorted(set(thresholds)):
                raise InputError('支点通行额度分档必须从零开始递增')
            for threshold, limit in bands:
                if threshold > support['capacity']:
                    raise InputError('支点分档超过支承额度')
                integer(limit, 0)
    order = p['span_order']
    if len(order) != len(p['spans']) or set(order) != set(p['spans']):
        raise InputError('桥跨顺序须覆盖全部桥跨')
    points = set()
    seats = set()
    for name, device in p['devices'].items():
        text(name)
        spans = device['spans']
        if not spans or not set(spans) <= p['spans'].keys() or not device['points']:
            raise InputError('设备缺少桥跨或必需测点')
        if device['type'] == 'bearing':
            if len(spans) != 1 or device['seat'] not in p['spans'][spans[0]]['supports']:
                raise InputError('支座须绑定单跨支点')
            place = (spans[0], device['seat'])
            if place in seats or p['spans'][spans[0]]['supports'][device['seat']]['temporary']:
                raise InputError('支座安装位置须为唯一永久支点')
            seats.add(place)
            for key in ('series', 'interface', 'generation'):
                text(device[key])
        elif (device['type'] != 'joint' or len(spans) > 2 or len(set(spans)) != len(spans)
              or (len(spans) == 2 and abs(order.index(spans[0]) - order.index(spans[1])) != 1)):
            raise InputError('伸缩装置须位于相邻桥跨')
        for point in device['points']:
            if text(point) in points:
                raise InputError('测点只能绑定一个设备')
            points.add(point)
    for lane, spec in p['lanes'].items():
        text(lane)
        if (spec['span'] not in p['spans'] or not spec['directions'] or not spec['devices']
                or not spec['supports'] or not set(spec['supports']) <= p['spans'][spec['span']]['supports'].keys()
                or any(d not in p['devices'] or spec['span'] not in p['devices'][d]['spans']
                       for d in spec['devices'])):
            raise InputError('车道依赖与所属桥跨不一致')
        integer(spec['total'], 0)
        if not spec['groups']:
            raise InputError('车道缺少轴组分类')
        for key, limit in spec['groups'].items():
            text(key)
            integer(limit, 0)
        for direction in spec['directions']:
            if direction not in ('forward', 'reverse'):
                raise InputError('方向须为 forward 或 reverse')


def register(v, p):
    validate(p)
    other = list(v.all('rules').values())
    require(all(r['bridge'] == p['bridge'] for r in other), 'BRIDGE_SCOPE', '首版仅支持单桥')
    require(not any(overlaps(p['start'], p['end'], r['start'], r['end']) for r in other),
            'RULE_OVERLAP', '规则版本有效期重叠')
    v.new('rules', text(p['version']), p['start'], p)
    return {'id': p['version'], 'after': 'registered'}


def rules(v, at):
    applicable = [r for r in v.all('rules', at).values() if inside(r['start'], r['end'], at)]
    require(len(applicable) == 1, 'RULE_UNKNOWN', '该业务时刻缺少核准的规则版本', at=at)
    return applicable[0]


def support_state(v, r, span, at=None):
    spec = r['spans'][span]
    state = v.get('support', span, at, required=False)
    if state:
        shares = {point: state['shares'].get(point, 0) for point in spec['supports']}
        require(sum(shares.values()) == sum(state['shares'].values()) == spec['total']
                and all(point in spec['supports'] and spec['supports'][point]['temporary']
                        for point in state['occupied'])
                and all(amount <= spec['supports'][point]['capacity'] for point, amount in shares.items()),
                'SUPPORT_VERSION', '本规则版本未覆盖已确认的实际支承')
        return {**state, 'shares': shares}
    return {'shares': {key: s['initial'] for key, s in spec['supports'].items()}, 'occupied': {}}

# -*- coding: utf-8 -*-
"""
联动规则引擎（纯逻辑，不碰串口，方便单测）

一条规则有两种形态：

1) 阈值型（开/关类）
- name: 氮偏低报警
  source: {device: NPK, keys: [N]}
  trigger: {op: '<', value: 300}
  release: {op: '>', value: 400}
  targets: [{kind: coil, channel: 0, on: true}]

   多条件写法（任一异常即动作，全部恢复才解除）
- name: 温湿度异常报警
  any:
    - source: {device: soil_th, keys: [temperature]}
      trigger: {op: outside, range: [18, 32]}
      release: {op: inside, range: [20, 30]}
    - source: {device: soil_th, keys: [humidity]}
      trigger: {op: outside, range: [40, 80]}
      release: {op: inside, range: [45, 75]}
  targets: [{kind: coil, channel: 6, on: true}]

2) 范围映射型（连续调值，例如光照 → 补光灯亮度）
- name: 自动补光控制
  mode: map
  source: {device: light_dev, keys: [light]}
  input: [0, 2000]
  output: [255, 0]
  target: {kind: register, device: light_strip, channel: 0}
  cooldown: 3
  change_threshold: 5
"""
import math

OPS = ('>', '>=', '<', '<=', '==', 'outside', 'inside')

# 日志里用的中文字段名
KEY_CN = {'temperature': '温度', 'humidity': '湿度', 'co2': 'CO₂',
          'light': '光照', 'N': '氮', 'P': '磷', 'K': '钾'}


def cond_match(cond, value):
    """判断某个数值是否满足条件"""
    if cond is None or value is None:
        return False
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return False
    op = cond.get('op')
    if op == 'outside':
        return value < cond['lo'] or value > cond['hi']
    if op == 'inside':
        return cond['lo'] <= value <= cond['hi']
    ref = cond.get('value')
    if op == '>':
        return value > ref
    if op == '>=':
        return value >= ref
    if op == '<':
        return value < ref
    if op == '<=':
        return value <= ref
    if op == '==':
        return value == ref
    return False


def cond_text(cond):
    if not cond:
        return ''
    op = cond.get('op')
    if op == 'outside':
        return '不在 %g ~ %g' % (cond['lo'], cond['hi'])
    if op == 'inside':
        return '在 %g ~ %g 之间' % (cond['lo'], cond['hi'])
    sym = {'>': '>', '>=': '≥', '<': '<', '<=': '≤', '==': '='}.get(op, op)
    return '%s %g' % (sym, cond['value'])


def agg_value(values, agg='first'):
    """把多字段聚合成一个数"""
    vals = [v for v in values if isinstance(v, (int, float))
            and not (isinstance(v, float) and math.isnan(v))]
    if not vals:
        return None
    if agg == 'min':
        return min(vals)
    if agg == 'max':
        return max(vals)
    if agg == 'avg':
        return sum(vals) / len(vals)
    if agg == 'sum':
        return sum(vals)
    return vals[0]


def group_metric(group, sensor_map):
    """取某个条件组要看的数值（取不到返回 None）"""
    src = group.get('source') or {}
    keys = src.get('keys') or []
    bucket = sensor_map.get(src.get('device'))
    if not bucket or not keys:
        return None
    vals = [bucket[k] for k in keys if k in bucket and bucket[k] is not None]
    if not vals:
        return None
    return agg_value(vals, src.get('agg') or 'first')


def rule_metric(rule, sensor_map):
    """兼容旧接口：单条件规则取指标值"""
    groups = rule.get('groups') or []
    return group_metric(groups[0], sensor_map) if groups else None


def _fmt(v):
    if v is None:
        return '无数据'
    return ('%.1f' % float(v)).rstrip('0').rstrip('.')


def _group_text(group, value, key):
    src = group['source']
    return '%s %s %s' % ('/'.join(KEY_CN.get(k, k) for k in src['keys']),
                         _fmt(value), cond_text(group[key]))


def _target_key(t):
    """同一个执行器（同一个 DO 通道 / 同一个寄存器通道）要落到同一个 key 上"""
    if t.get('kind') == 'coil':
        return 'coil:%d' % int(t.get('channel') or 0)
    return 'reg:%s:%d' % (t.get('device') or '', int(t.get('channel') or 0))


def _target_want(t, firing):
    """这个目标在"动作 / 恢复"两种情况下应该是多少"""
    if t.get('kind') == 'coil':
        on = bool(t.get('on', True))
        return on if firing else (not on)
    return int(t.get('value', 0)) if firing else int(t.get('release_value', 0))


def _target_text(t, want):
    if t.get('kind') == 'coil':
        return '%s DO%d' % ('打开' if want else '关闭', t.get('channel'))
    return '写 %s 通道%s = %d' % (t.get('device', '?'), t.get('channel'), want)


def _cond_true(c, sensor_map):
    """单个条件（含取反）现在成立吗。没数据一律不算成立。"""
    v = group_metric(c, sensor_map)
    if v is None:
        return False
    ok = cond_match(c.get('trigger'), v)
    return (not ok) if c.get('neg') else ok


def _cond_text_full(c, sensor_map):
    v = group_metric(c, sensor_map)
    txt = _group_text(c, v, 'trigger')
    return ('非（%s）' % txt) if c.get('neg') else txt


def _split_blocks(conds):
    """按"或"把条件切成若干"且块"——先且后或，等价于 或 of 且

        A 或 B 且 C 或 D 且 E   ==>   A ∨ (B∧C) ∨ (D∧E)
    """
    blocks, cur = [], [conds[0]]
    for c in conds[1:]:
        if (c.get('join') or 'or') == 'or':
            blocks.append(cur)
            cur = [c]
        else:
            cur.append(c)
    blocks.append(cur)
    return blocks


def _block_text(blk, sensor_map):
    out = ''
    for i, c in enumerate(blk):
        t = _cond_text_full(c, sensor_map)
        out = t if i == 0 else (out + ' 且 ' + t)
    return out


def expr_text(r, sensor_map=None):
    """给人看的逻辑表达式（页面/日志里显示"与或非"关系）"""
    conds = r.get('groups') or []
    if not conds:
        return ''
    parts = []
    for blk in _split_blocks(conds):
        if sensor_map is None:
            parts.append('(x)')
        else:
            parts.append('(' + _block_text(blk, sensor_map) + ')')
    return ' 或 '.join(parts)


def _judge(r, sensor_map, st):
    """算一条阈值规则这一轮的判决：('fire'|'release'|'hold', 说明文字)

    条件之间：且(and) 优先，或(or) 其次；每个条件可以取反(neg)。
    任一组成立 -> 触发；所有条件都解除 -> 恢复；其余 -> 不动。
    """
    conds = r.get('groups') or []
    if not conds:
        return None, ''

    fired_blocks = [blk for blk in _split_blocks(conds)
                    if all(_cond_true(c, sensor_map) for c in blk)]
    st['active'] = bool(fired_blocks)
    if fired_blocks:
        return 'fire', ' 或 '.join(_block_text(blk, sensor_map) for blk in fired_blocks)

    released, all_released = [], True
    for c in conds:
        m = group_metric(c, sensor_map)
        if c.get('neg'):
            # 取反条件：原条件一成立，这个条件就不再成立 -> 视为解除
            ok = (m is not None) and cond_match(c.get('trigger'), m)
            if ok:
                released.append('%s 恢复（"非"不再成立）'
                                % '/'.join(KEY_CN.get(k, k) for k in c['source']['keys']))
        elif c.get('release'):
            ok = cond_match(c['release'], m)
            if ok:
                released.append(_group_text(c, m, 'release'))
        else:
            raw = cond_match(c['trigger'], m) if m is not None else False
            ok = (m is not None) and (not raw)
            if ok:
                released.append('%s 恢复正常'
                                % '/'.join(KEY_CN.get(k, k) for k in c['source']['keys']))
        all_released = all_released and ok
    if all_released:
        return 'release', '；'.join(released) or '条件解除'
    return 'hold', ''            # 落在缓冲带，保持原状


def evaluate(rules, sensor_map, rule_state, now, apply_action, log, get_state=None):
    """逐条评估规则；阈值型按【目标执行器】仲裁，映射型单独跑。

    仲裁（多个传感器抢同一个执行器时的规矩）：
      只要有一条规则"触发"        -> 这个目标进入动作态
      否则若全部规则都"解除"       -> 这个目标恢复
      否则（没人触发、有人还在缓冲带）-> 保持原状，不下发

    这样两条规则同时打同一个 DO 就不会再互相覆盖（以前会每轮打架）。
    """
    acted = 0
    plan, order = {}, []

    for r in rules:
        name = r['name']
        if not r.get('enabled', True):
            continue
        st = rule_state.setdefault(name, {'active': False, 'last': 0.0})

        if r.get('mode') == 'map':
            if _eval_map(r, sensor_map, st, now, apply_action, log):
                acted += 1
            continue

        verdict, why = _judge(r, sensor_map, st)
        if verdict is None:                     # 规则没有目标
            continue
        for t in (r.get('targets') or []):
            k = _target_key(t)
            if k not in plan:
                plan[k] = {'target': t, 'fire': [], 'release': [], 'hold': []}
                order.append(k)
            plan[k][verdict].append({'rule': r, 'st': st, 'why': why})

    for k in order:
        grp = plan[k]
        t = grp['target']
        if grp['fire']:
            firing = True
            why = '；'.join(x['why'] for x in grp['fire'])
            primary = grp['fire'][0]
        elif grp['release'] and not grp['hold']:
            firing = False
            why = '；'.join(x['why'] for x in grp['release']) or '条件解除'
            primary = grp['release'][0]
        else:
            continue                            # 缓冲带：这一轮不碰它

        want = _target_want(t, firing)

        # 已经是想要的状态了就不用再下发（寄存器型要按数值比，不能按真假比）
        if get_state is not None:
            actual = get_state(t)
            if actual is not None:
                if t.get('kind') == 'coil':
                    same = (bool(actual) == bool(want))
                else:
                    same = (int(actual) == int(want))
                if same:
                    continue

        # 防抖：同一个目标取所有相关规则里最大的防抖时间，最保守
        ivs = [x['rule'].get('min_interval', 0)
               for x in (grp['fire'] + grp['release'] + grp['hold'])]
        debounce = max(ivs) if ivs else 0
        tst = rule_state.setdefault('@' + k, {'last': 0.0})
        if (now - tst.get('last', 0)) < debounce:
            continue

        ok, tx, rx, err = apply_action(t, want, primary['rule'])
        tst['last'] = now
        acted += 1
        log(primary['rule']['name'], '%s → %s' % (why, _target_text(t, want)),
            ok, tx, rx, err)
    return acted


def _eval_map(r, sensor_map, st, now, apply_action, log):
    """范围映射：传感器值线性映射成执行器输出值（灯带亮度这类）"""
    src = r['source']
    bucket = sensor_map.get(src['device']) or {}
    vals = [bucket[k] for k in src['keys'] if k in bucket and bucket[k] is not None]
    if not vals:
        return False
    v = float(vals[0])
    in_lo, in_hi = float(r['input'][0]), float(r['input'][1])
    out_lo, out_hi = float(r['output'][0]), float(r['output'][1])
    if in_hi == in_lo:
        return False
    ratio = (v - in_lo) / (in_hi - in_lo)
    ratio = max(0.0, min(1.0, ratio))
    out = int(round(out_lo + ratio * (out_hi - out_lo)))

    st['active'] = True
    last = st.get('last_out')
    if last is not None and abs(out - last) < r.get('change_threshold', 1):
        return False                      # 变化太小，不下发
    elapsed = now - st.get('last', 0)
    if 0 <= elapsed < r.get('cooldown', 0):
        return False                      # 冷却中

    ok, tx, rx, err = apply_action(r['target'], out, None)
    st['last'] = now
    prev = st.get('last_out')
    if ok:
        st['last_out'] = out

    # 用"亮变暗 / 暗变亮 + 数值变化"表达，比单纯打印数字直观
    if prev is None:
        move = '首次下发 %d' % out
    elif out == prev:
        move = '亮度不变 %d' % out
    elif out < prev:
        move = '亮变暗（%d → %d）' % (prev, out)
    else:
        move = '暗变亮（%d → %d）' % (prev, out)

    key = src['keys'][0] if src.get('keys') else 'value'
    log(r['name'], '%s %s → %s%s'
        % (KEY_CN.get(key, key), _fmt(v), move, '' if ok else ' 失败：' + err),
        ok, tx, rx, err)
    return True


def _targets_text(targets, active):
    parts = []
    for t in targets:
        if t['kind'] == 'coil':
            want = bool(t.get('on', True)) if active else (not bool(t.get('on', True)))
            parts.append('%s %s' % ('打开' if want else '关闭', 'DO%d' % t['channel']))
        else:
            val = t.get('value', 0) if active else t.get('release_value', 0)
            parts.append('写 %s 通道%d = %d' % (t.get('device', '?'), t['channel'], val))
    return '、'.join(parts)


def _targets_text_forced(targets, active):
    parts = []
    for t in targets:
        if t['kind'] == 'coil':
            parts.append('%s DO%d' % ('打开' if active else '关闭', t['channel']))
        else:
            val = t.get('value', 0) if active else t.get('release_value', 0)
            parts.append('写 %s 通道%d = %d' % (t.get('device', '?'), t['channel'], val))
    return '、'.join(parts)


def _fire(targets, active, apply_action):
    """（兼容旧接口）按 active 执行动作，coil 用 on 取反"""
    oks, txs, rxs, errs = True, [], [], []
    for t in targets:
        if t['kind'] == 'coil':
            want = bool(t.get('on', True)) if active else (not bool(t.get('on', True)))
            ok, tx, rx, err = apply_action(t, want, None)
        else:
            val = t.get('value', 0) if active else t.get('release_value', 0)
            ok, tx, rx, err = apply_action(t, val, None)
        oks = oks and ok
        if tx:
            txs.append(tx)
        if rx:
            rxs.append(rx)
        if err:
            errs.append(err)
    return oks, ' | '.join(txs), ' | '.join(rxs), '; '.join(errs)


def _fire_forced(targets, active, apply_action):
    """强制把目标设成 active 指定的状态（不再对 on 取反）"""
    oks, txs, rxs, errs = True, [], [], []
    for t in targets:
        if t['kind'] == 'coil':
            ok, tx, rx, err = apply_action(t, bool(active), None)
        else:
            val = t.get('value', 0) if active else t.get('release_value', 0)
            ok, tx, rx, err = apply_action(t, val, None)
        oks = oks and ok
        if tx:
            txs.append(tx)
        if rx:
            rxs.append(rx)
        if err:
            errs.append(err)
    return oks, ' | '.join(txs), ' | '.join(rxs), '; '.join(errs)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通过本机 Zabbix API 创建「NCM 网络设备配置备份监控」模板并关联到 Zabbix server 主机。

幂等：重复执行会复用已存在的模板 / 监控项 / 触发器，不会重复创建。
用法：python3 /opt/oxidized-backup/monitor/zabbix_setup.py
"""
import json
import sys
import urllib.request

URL = 'http://127.0.0.1/api_jsonrpc.php'
USER, PASS = 'Admin', 'zabbix'
TEMPLATE = 'NCM-Backup-Monitor'          # 技术名，触发器表达式里引用
TEMPLATE_NAME = 'NCM 网络设备配置备份监控'  # 界面显示名
GROUP = 'Templates/Network devices'
HOST = 'Zabbix server'


def call(method, params, tok=None):
    d = {'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1}
    headers = {'Content-Type': 'application/json-rpc'}
    # Zabbix 8.0 起用 Authorization: Bearer，不再接受 JSON-RPC 的 "auth" 字段
    if tok:
        headers['Authorization'] = 'Bearer ' + tok
    req = urllib.request.Request(URL, data=json.dumps(d).encode('utf-8'), headers=headers)
    out = json.loads(urllib.request.urlopen(req, timeout=20).read().decode('utf-8'))
    if 'error' in out:
        raise RuntimeError('%s -> %s' % (method, out['error']))
    return out['result']


def main():
    tok = call('user.login', {'username': USER, 'password': PASS})
    print('Zabbix API', call('apiinfo.version', {}))

    # 1. 模板组
    g = call('templategroup.get', {'output': ['groupid'], 'filter': {'name': [GROUP]}}, tok)
    if g:
        gid = g[0]['groupid']
    else:
        gid = call('templategroup.create', {'name': GROUP}, tok)['groupids'][0]
    print('template group:', gid)

    # 2. 模板
    t = call('template.get', {'output': ['templateid'], 'filter': {'host': [TEMPLATE]}}, tok)
    if t:
        tid = t[0]['templateid']
        print('template exists:', tid)
    else:
        tid = call('template.create', {
            'host': TEMPLATE, 'name': TEMPLATE_NAME,
            'groups': [{'groupid': gid}],
            'description': 'Oxidized / NCM 网络设备配置备份监控：采集状态、备份超期、配置变更、归档与告警。'
                           '数据取自 /opt/oxidized-backup/monitor/zabbix_ncm.py 的 agent UserParameter。'}, tok)['templateids'][0]
        print('template created:', tid)

    # 3. 已有监控项
    exist = {i['key_']: i['itemid'] for i in call('item.get', {
        'output': ['itemid', 'key_'], 'hostids': tid}, tok)}

    def add_item(key, name, value_type=3, delay='1m', master=None, preproc=None, units='', description=''):
        if key in exist:
            return exist[key]
        p = {'name': name, 'key_': key, 'hostid': tid,
             'type': 18 if master else 0, 'value_type': value_type,
             'delay': delay, 'description': description, 'history': '7d'}
        if value_type in (0, 3):
            p['trends'] = '90d'
        if units:
            p['units'] = units
        if master:
            p['master_itemid'] = master
        if preproc:
            p['preprocessing'] = [{'type': 12, 'params': preproc,
                                   'error_handler': 0, 'error_handler_params': ''}]
        iid = call('item.create', p, tok)['itemids'][0]
        exist[key] = iid
        print('  item:', key, iid)
        return iid

    master = add_item('ncm.metrics', 'NCM: 指标主项（JSON）', value_type=4, delay='1m',
                      description='由 zabbix_ncm.py metrics 输出的完整指标，供 dependent items 用 JSONPath 拆分')
    scalars = [
        ('ncm.ping', 'NCM: 管理程序可用性', 3, '1m', None, ''),
        ('ncm.oxidized.up', 'NCM: Oxidized 服务可达', 3, '0', master, '$.oxidized_up'),
        ('ncm.devices', 'NCM: 设备总数', 3, '0', master, '$.devices'),
        ('ncm.collection.ok', 'NCM: 采集正常设备数', 3, '0', master, '$.collection.ok'),
        ('ncm.collection.bad', 'NCM: 采集失败设备数', 3, '0', master, '$.collection.bad'),
        ('ncm.collection.unknown', 'NCM: 尚未采集设备数', 3, '0', master, '$.collection.unknown'),
        ('ncm.stale', 'NCM: 备份超期设备数', 3, '0', master, '$.stale'),
        ('ncm.archive.files', 'NCM: 归档文件数', 3, '0', master, '$.archive_files'),
        ('ncm.alerts.24h', 'NCM: 近 24 小时告警数', 3, '0', master, '$.alerts_24h'),
        ('ncm.git.head', 'NCM: Git 最新提交', 1, '0', master, '$.git_head'),
    ]
    for key, name, vt, delay, mst, pp in scalars:
        add_item(key, name, vt, delay, mst, pp)

    # 4. 触发器
    trig = {t['description']: t['triggerid'] for t in call('trigger.get', {
        'output': ['triggerid', 'description'], 'hostids': tid, 'inherited': False}, tok)}
    defs = [
        ('NCM: 管理程序不可用', 'last(/%s/ncm.ping)=0' % TEMPLATE, 5),
        ('NCM: Oxidized 采集服务不可达', 'last(/%s/ncm.oxidized.up)=0' % TEMPLATE, 5),
        ('NCM: 存在设备采集失败', 'last(/%s/ncm.collection.bad)>0' % TEMPLATE, 4),
        ('NCM: 存在备份超期设备', 'last(/%s/ncm.stale)>0' % TEMPLATE, 3),
        ('NCM: 近 24 小时告警较多', 'min(/%s/ncm.alerts.24h,5m)>20' % TEMPLATE, 2),
    ]
    for desc, expr, prio in defs:
        if desc in trig:
            continue
        r = call('trigger.create', {'description': desc, 'expression': expr,
                                    'priority': prio, 'comments':
                                    '由 zabbix_setup.py 创建；阈值可在触发器表达式中调整。'}, tok)
        print('  trigger:', desc, r['triggerids'][0])

    # 5. 自动发现规则 + 原型
    # Zabbix 8 把 drule.* 改名为 discoveryrule.*，ID 字段为 itemid
    rules = call('discoveryrule.get', {'output': ['itemid'], 'templateids': tid,
                                       'filter': {'key_': ['ncm.discovery']}}, tok)
    if rules:
        rid = rules[0]['itemid']
        print('discovery rule exists:', rid)
    else:
        rid = call('discoveryrule.create', {
            'name': 'NCM: 设备自动发现', 'key_': 'ncm.discovery',
            'hostid': tid, 'type': 0, 'delay': '5m', 'lifetime': '7d',
            'description': '从 router.db 发现设备，宏 {#DEVNAME} / {#DEVIP} / {#MODEL} / {#GROUP}',
            'filter': {'conditions': []},
        }, tok)['itemids'][0]
        print('discovery rule created:', rid)

    vm = call('valuemap.get', {'output': ['valuemapid'], 'hostids': tid,
                               'filter': {'name': ['NCM 采集状态']}}, tok)
    if vm:
        vmid = vm[0]['valuemapid']
    else:
        vmid = call('valuemap.create', {'hostid': tid, 'name': 'NCM 采集状态',
                                        'mappings': [
                                            {'value': '0', 'newvalue': '未采集'},
                                            {'value': '1', 'newvalue': '正常'},
                                            {'value': '2', 'newvalue': '失败'}]}, tok)['valuemapids'][0]
        print('  valuemap:', vmid)
    protos = {i['key_']: i['itemid'] for i in call('itemprototype.get', {
        'output': ['itemid', 'key_'], 'discoveryids': rid}, tok)}
    if 'ncm.device.status[{#DEVNAME}]' not in protos:
        r = call('itemprototype.create', {
            'name': 'NCM: 设备 {#DEVNAME} 采集状态',
            'key_': 'ncm.device.status[{#DEVNAME}]',
            'hostid': tid, 'ruleid': rid, 'type': 0, 'value_type': 3,
            'delay': '1m', 'history': '7d', 'trends': '90d',
            'description': '0=未采集 1=正常 2=失败',
            'valuemapid': vmid,
        }, tok)
        print('  item prototype:', r['itemids'][0])
    tps = {t['description'] for t in call('triggerprototype.get', {
        'output': ['triggerid', 'description'], 'discoveryids': rid}, tok)}
    desc = 'NCM: 设备 {#DEVNAME} 采集失败'
    if desc not in tps:
        r = call('triggerprototype.create', {
            'description': desc,
            'expression': 'last(/%s/ncm.device.status[{#DEVNAME}])=2' % TEMPLATE,
            'priority': 4,
            'comments': '由 LLD 自动创建，设备被删除 7 天后自动消失。',
        }, tok)
        print('  trigger prototype:', desc, r['triggerids'][0])

    # 6. 关联到 Zabbix server 主机
    hosts = call('host.get', {'output': ['hostid', 'host'],
                              'filter': {'host': [HOST]}}, tok)
    if hosts:
        hid = hosts[0]['hostid']
        linked = call('template.get', {'output': ['templateid'], 'hostids': hid}, tok)
        if tid not in [x['templateid'] for x in linked]:
            call('host.update', {'hostid': hid,
                                 'templates': [{'templateid': tid}] + linked}, tok)
            print('template linked to host:', hid)
        else:
            print('template already linked to host:', hid)

    print('DONE. 模板:', TEMPLATE, 'templateid=', tid)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        print('ERROR:', type(e).__name__, e)
        sys.exit(1)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zabbix Agent UserParameter 取数脚本（只用标准库）

用法：
  zabbix_ncm.py metrics              输出完整指标 JSON（作为 master item）
  zabbix_ncm.py discovery            输出设备低级别发现 JSON
  zabbix_ncm.py device <设备名>      输出 0=未采集 1=正常 2=失败
  zabbix_ncm.py scalar a.b.c         按点路径取标量值
  zabbix_ncm.py ping                 1/0，管理程序是否可用

令牌直接读 /opt/oxidized-backup/config/system_config.json 的 zabbix.token，
与「系统配置」页面保持单一数据源，不在脚本里另存一份密钥。
"""
import json
import sys
import urllib.parse
import urllib.request

BASE = 'http://127.0.0.1:8080'
CFG = '/opt/oxidized-backup/config/system_config.json'


def token():
    try:
        with open(CFG, 'r', encoding='utf-8') as f:
            return json.load(f).get('zabbix', {}).get('token', '')
    except Exception:
        return ''


def get(path, params=None):
    p = dict(params or {})
    t = token()
    if t:
        p['token'] = t
    url = BASE + path + ('?' + urllib.parse.urlencode(p) if p else '')
    with urllib.request.urlopen(url, timeout=8) as r:
        return json.loads(r.read().decode('utf-8'))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'ping'
    try:
        if cmd == 'metrics':
            print(json.dumps(get('/api/monitor/metrics'), ensure_ascii=False, separators=(',', ':')))
        elif cmd == 'discovery':
            print(json.dumps(get('/api/monitor/discovery'), ensure_ascii=False, separators=(',', ':')))
        elif cmd == 'device':
            url = BASE + '/api/monitor/device?' + urllib.parse.urlencode(
                {'name': sys.argv[2], 'token': token()})
            print(urllib.request.urlopen(url, timeout=8).read().decode().strip())
        elif cmd == 'scalar':
            d = get('/api/monitor/metrics')
            for k in sys.argv[2].split('.'):
                d = d.get(k, 0) if isinstance(d, dict) else 0
            print(d if isinstance(d, (int, float)) else (1 if d is True else 0 if d is False else str(d)))
        elif cmd == 'ping':
            print(1 if get('/api/monitor/metrics').get('ok') else 0)
        else:
            print('0')
    except Exception:
        print('0' if cmd in ('ping', 'device', 'scalar') else '{"data":[]}' if cmd == 'discovery' else '{}')


if __name__ == '__main__':
    main()

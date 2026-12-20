#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NCM v1.2.0 扩展：统一 SQLite 持久化 / LDAP 用户导入 / Zabbix 数据面 /
AI 模型加载 / 数据备份恢复 / Zabbix 风格主机克隆。

设计原则：
  1. 所有管理侧 JSON 配置以 SQLite 为主存储，JSON 文件降级为「冷备镜像」，
     保证宿主机上的 rotate_last5.rb、zabbix_ncm.py 等脚本仍能直接读文件。
  2. 不改动 Oxidized 强依赖的 router.db / config / configs.git。
  3. 仅使用标准库 + 已有 ldap3（可选）。
"""
import os
import re
import io
import json
import time
import glob
import base64
import shutil
import sqlite3
import hashlib
import secrets
import zipfile
import threading
import urllib.parse
import urllib.request
from datetime import datetime
from functools import wraps

from flask import request, jsonify, Response

C = {}
_lock = threading.Lock()


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _conf_dir():
    return C.get('CONFIG_DIR') or os.environ.get('OX_CONFIG_DIR', '/data/oxidized-config')


def db_path():
    return os.path.join(_conf_dir(), 'ncm.db')


def _con():
    con = sqlite3.connect(db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=NORMAL')
    return con


# ============================================================
# 统一持久化：kv 表存 JSON 文档 + users 表
# ============================================================
JSON_KEYS = ('system_config.json', 'roles.json', 'groups.json', 'device_groups.json', 'users.json')


def kv_json_get(key, default=None):
    """读 JSON 文档：优先 SQLite kv，首次从同名文件迁移并落库。"""
    if key not in JSON_KEYS:
        key = os.path.basename(str(key))
    con = _con()
    try:
        row = con.execute("SELECT v FROM kv WHERE k=?", ('json:' + key,)).fetchone()
        if row:
            try:
                return json.loads(row['v'])
            except Exception:
                pass
        p = os.path.join(_conf_dir(), key)
        if os.path.isfile(p):
            try:
                with open(p, 'r', encoding='utf-8') as f:
                    v = json.load(f)
            except Exception:
                return default
            con.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)",
                        ('json:' + key, json.dumps(v, ensure_ascii=False)))
            con.commit()
            return v
        return default
    finally:
        con.close()


def kv_json_set(key, value, cold=True):
    """写 JSON 文档：先写 SQLite，再原子刷新冷备文件（600）。"""
    if key not in JSON_KEYS:
        key = os.path.basename(str(key))
    with _lock:
        con = _con()
        try:
            con.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)",
                        ('json:' + key, json.dumps(value, ensure_ascii=False)))
            con.commit()
        finally:
            con.close()
    if cold:
        try:
            p = os.path.join(_conf_dir(), key)
            tmp = p + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(value, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except Exception:
                pass
            os.replace(tmp, p)
        except Exception:
            pass
    return True


def load_users():
    """用户主存 SQLite users 表；首次自动迁移 users.json。"""
    con = _con()
    try:
        con.execute('''CREATE TABLE IF NOT EXISTS users(
            username TEXT PRIMARY KEY, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
            source TEXT NOT NULL DEFAULT 'local', display TEXT DEFAULT '', permissions TEXT DEFAULT '',
            enabled INTEGER DEFAULT 1, created_at TEXT, updated_at TEXT)''')
        con.commit()
        rows = con.execute('SELECT * FROM users ORDER BY username').fetchall()
        if rows:
            return [dict(r) for r in rows]
    finally:
        con.close()
    p = os.path.join(_conf_dir(), 'users.json')
    data = []
    if os.path.isfile(p):
        try:
            with open(p, 'r', encoding='utf-8') as f:
                d = json.load(f)
            if isinstance(d, list):
                data = d
        except Exception:
            pass
    if data:
        save_users(data)
        return load_users()
    return []


def save_users(users):
    """整表替换（调用方总是传完整列表），并刷新 users.json 冷备。"""
    with _lock:
        con = _con()
        try:
            con.execute('''CREATE TABLE IF NOT EXISTS users(
                username TEXT PRIMARY KEY, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
                source TEXT NOT NULL DEFAULT 'local', display TEXT DEFAULT '', permissions TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1, created_at TEXT, updated_at TEXT)''')
            con.execute('DELETE FROM users')
            for u in users:
                con.execute('''INSERT OR REPLACE INTO users
                    (username,password_hash,role,source,display,permissions,enabled,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?)''',
                    (u.get('username', ''), u.get('password_hash', ''), u.get('role', 'user'),
                     u.get('source', 'local'), u.get('display', ''),
                     json.dumps(u.get('permissions') or [], ensure_ascii=False),
                     1 if u.get('enabled', 1) else 0, u.get('created_at') or _now(), _now()))
            con.commit()
        finally:
            con.close()
    # 冷备里只保留必要字段，避免把 DB 特有列泄漏给旧脚本
    cold = [{'username': u.get('username'), 'password_hash': u.get('password_hash'),
             'role': u.get('role'), 'source': u.get('source', 'local'),
             'display': u.get('display', '')} for u in users]
    kv_json_set('users.json', cold)
    return True


def user_public(u):
    return {'username': u.get('username'), 'role': u.get('role'),
            'source': u.get('source', 'local'), 'display': u.get('display', ''),
            'enabled': bool(u.get('enabled', 1)),
            'permissions': u.get('permissions') if isinstance(u.get('permissions'), list)
                           else _json_list(u.get('permissions'))}


def _json_list(v):
    try:
        return json.loads(v) if isinstance(v, str) and v else []
    except Exception:
        return []


def db_snapshot(path=None):
    """用 SQLite backup API 生成一致性快照（WAL 模式下也安全）。"""
    path = path or (db_path() + '.snapshot')
    src = sqlite3.connect(db_path(), timeout=15)
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return path


# ============================================================
# LDAP / AD：示例配置、域用户查询、选择性导入
# ============================================================
AD_EXAMPLE = {
    'enabled': True,
    'host': 'ad.example.com',
    'port': 389,
    'use_ssl': False,
    'start_tls': False,
    'verify_cert': False,
    'bind_dn': 'CN=svc-ncm,OU=ServiceAccounts,DC=example,DC=com',
    'bind_password': '<域服务账号密码>',
    'base_dn': 'DC=example,DC=com',
    'user_filter': '(&(objectClass=user)(sAMAccountName={username})(!(userAccountControl:1.2.840.113556.1.4.803:=2)))',
    'user_dn_template': '',
    'attr_username': 'sAMAccountName',
    'attr_display': 'displayName',
    'attr_group': 'memberOf',
    'default_role': 'auditor',
    'auto_create': False,
    'timeout': 8,
    'group_role_map': {
        'CN=NetAdmin,OU=Groups,DC=example,DC=com': 'admin',
        'CN=NetOperator,OU=Groups,DC=example,DC=com': 'operator',
        'CN=NetViewer,OU=Groups,DC=example,DC=com': 'auditor',
    },
}
AD_EXAMPLE_DOC = [
    'AD 域控地址填域名或 IP；LDAPS 用 636 + use_ssl=true，389 + start_tls=true 也可。',
    'bind_dn 用一个只读服务账号（能检索域用户即可），密码填在 bind_password。',
    'base_dn 是检索根；user_filter 中 {username} 会被登录账号替换，示例已排除禁用账号。',
    'group_role_map 把 AD 组 DN（或名称片段）映射到 NCM 角色；未命中时用 default_role。',
    '建议把 auto_create 关闭：改为在「LDAP / AD 域登录 → 查询域用户」中选择导入，再由管理员手动授权。',
    '导入的域账号本地密码为不可登录的随机串，只能用域密码登录；改密、禁用请在 AD 侧完成。',
]


def _ldap_server(cfg):
    from ldap3 import Server, Tls, ALL
    import ssl
    tls = None
    if cfg.get('use_ssl') or cfg.get('start_tls'):
        tls = Tls(validate=ssl.CERT_REQUIRED if cfg.get('verify_cert') else ssl.CERT_NONE)
    return Server(cfg.get('host', ''), port=int(cfg.get('port', 389) or 389),
                  use_ssl=bool(cfg.get('use_ssl')), tls=tls, get_info=ALL,
                  connect_timeout=int(cfg.get('timeout', 8) or 8))


def ldap_search_users(cfg, keyword='', limit=200):
    """用 bind_dn 检索域用户，返回可导入的账号清单（绝不含密码）。"""
    try:
        from ldap3 import Connection, SUBTREE
    except Exception as e:
        return None, '服务端未安装 ldap3：%s' % e
    if not cfg.get('host'):
        return None, '未配置 LDAP 服务器地址'
    try:
        server = _ldap_server(cfg)
        bind_dn = cfg.get('bind_dn') or ''
        con = Connection(server, user=bind_dn or None,
                         password=cfg.get('bind_password') or None,
                         auto_bind=bool(bind_dn),
                         receive_timeout=int(cfg.get('timeout', 8) or 8))
        if not bind_dn:
            con.open()
        attr_u = cfg.get('attr_username') or 'sAMAccountName'
        attr_d = cfg.get('attr_display') or 'displayName'
        attr_g = cfg.get('attr_group') or 'memberOf'
        kw = str(keyword or '').strip().replace('\\', '\\5c').replace('*', '\\2a')
        kw = kw.replace('(', '\\28').replace(')', '\\29')
        flt = '(&(objectClass=user)(%s=*%s*))' % (attr_u, kw) if kw else '(&(objectClass=user)(%s=*))' % attr_u
        con.search(cfg.get('base_dn') or '', flt, SUBTREE,
                   attributes=[attr_u, attr_d, attr_g, 'distinguishedName', 'userAccountControl'],
                   size_limit=max(1, min(int(limit or 200), 1000)))
        out = []
        for e in con.entries:
            try:
                un = str(getattr(e, attr_u, '') or '')
                if not un:
                    continue
                disp = str(getattr(e, attr_d, '') or '')
                gr = getattr(e, attr_g, None)
                groups = list(gr.values) if hasattr(gr, 'values') else ([str(gr)] if gr else [])
                uac = getattr(e, 'userAccountControl', None)
                disabled = False
                if uac is not None:
                    try:
                        disabled = bool(int(str(uac)) & 2)
                    except Exception:
                        pass
                out.append({'username': un, 'display': disp,
                            'dn': str(e.entry_dn),
                            'groups': [str(x) for x in groups],
                            'disabled': disabled})
            except Exception:
                continue
        con.unbind()
        return {'users': out, 'total': len(out), 'filter': flt}, ''
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, str(e)[:200])


def ldap_import_users(users, default_role='auditor', overwrite=False):
    """把勾选的域用户写入 users 表（本地哈希为不可登录随机串）。"""
    cur = load_users()
    by_name = {u['username']: u for u in cur}
    added, updated, skipped = [], [], []
    for item in users or []:
        un = str(item.get('username') or '').strip()
        if not re.match(r'^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$', un):
            skipped.append(un or '(空)')
            continue
        role = str(item.get('role') or default_role or 'auditor')
        rec = {'username': un, 'role': role, 'source': 'ldap',
               'display': str(item.get('display') or ''),
               'password_hash': by_name[un]['password_hash'] if un in by_name else
               C['generate_password_hash'](secrets.token_urlsafe(48)),
               'enabled': 1, 'created_at': _now()}
        if un in by_name:
            if not overwrite:
                skipped.append(un)
                continue
            cur = [x for x in cur if x['username'] != un]
            updated.append(un)
        else:
            added.append(un)
        cur.append(rec)
    save_users(cur)
    return {'added': added, 'updated': updated, 'skipped': skipped,
            'total': len(cur), 'role': default_role}


# ============================================================
# Zabbix 数据面：HTTP agent 可直接消费的端点 + 一键启用 + 模板
# ============================================================
def zabbix_cfg():
    return (C['load_config']() or {}).get('zabbix', {})


def _zbx_token_ok(cfg):
    if not cfg.get('enabled', True):
        return False, 'Zabbix 监控接口未启用'
    tok = request.args.get('token') or request.headers.get('X-NCM-Token') or ''
    want = cfg.get('token') or ''
    if tok:
        return (True, '') if want and secrets.compare_digest(tok, want) else (False, '令牌无效，请检查 {$NCM.TOKEN}')
    if cfg.get('allow_loopback') and (request.remote_addr or '') in ('127.0.0.1', '::1', '172.18.0.1', '172.18.0.2'):
        return True, ''
    if not want and cfg.get('allow_loopback'):
        return True, ''
    return False, '令牌无效，请在系统配置 → Zabbix 监控中复制令牌或启用本机免令牌'


def zabbix_data(kind, name=''):
    """构造 Zabbix HTTP agent 所需的数据格式（不依赖宿主机 agent 脚本）。"""
    if kind == 'ping':
        return '1'
    if kind == 'metrics':
        try:
            p = C['ncm_ext'].metrics_payload()
        except Exception:
            p = {'ok': True}
        if isinstance(p, dict):
            p.setdefault('ok', True)
            p.setdefault('ts', _now())
        return p
    if kind == 'discovery':
        try:
            d = C['ncm_ext'].metrics_payload()
        except Exception:
            d = {}
        by_name = {}
        for n in (d.get('nodes') or []):
            if isinstance(n, dict):
                by_name[n.get('name')] = n.get('status', 0)
        rows = []
        for dev in C['read_devices']():
            rows.append({'{#DEVNAME}': dev['name'], '{#DEVIP}': dev['ip'],
                         '{#MODEL}': dev['model'], '{#GROUP}': dev['group'],
                         '{#ACCOUNT_GROUP}': dev['group'],
                         '{#STATUS}': str(by_name.get(dev['name'], 0))})
        return {'data': rows}
    if kind == 'device':
        try:
            d = C['ncm_ext'].metrics_payload()
        except Exception:
            d = {}
        nodes = d.get('nodes') or []
        for n in nodes:
            if isinstance(n, dict) and n.get('name') == name:
                num = n.get('status', 0)
                try:
                    return str(int(num))
                except Exception:
                    return '0'
        return '0'
    return {}


def zabbix_enable(auto_import=False):
    """一键启用：打开接口、生成令牌，可选把 HTTP 模板直接导入 Zabbix。"""
    cfg = C['load_config']()
    z = cfg.setdefault('zabbix', {})
    z['enabled'] = True
    if not z.get('token'):
        z['token'] = secrets.token_hex(12)
    cfg['version'] = int(cfg.get('version', 1)) + 1
    C['save_config'](cfg)
    # 对外可达地址优先用 .env 的 NCM_PUBLIC_HOST，其次用请求的 Host
    public = os.environ.get('NCM_PUBLIC_HOST', '').strip()
    host = (request.host or public or 'localhost:8080')
    if public or host.startswith(('127.0.0.1', 'localhost', '172.18.')):
        host = public or host
    base = 'http://' + host
    out = {'ok': True, 'enabled': True, 'token': z['token'],
           'base_url': base,
           'macros': {'{$NCM.URL}': base, '{$NCM.TOKEN}': z['token']},
           'endpoints': [
               base + '/api/zabbix/data?kind=metrics&token=' + z['token'],
               base + '/api/zabbix/data?kind=discovery&token=' + z['token'],
               base + '/api/zabbix/data?kind=device&name={#DEVNAME}&token=' + z['token'],
               base + '/api/zabbix/data?kind=ping&token=' + z['token'],
           ],
           'template_url': base + '/api/zabbix/http-template',
           'template': zabbix_http_template(z['token'])}
    if auto_import:
        r, err = zabbix_import_template(out['template'])
        out['import'] = r if r else {'ok': False, 'error': err}
        if r and r.get('ok'):
            out['import_note'] = '模板已导入 Zabbix，请在 Zabbix 主机上关联模板并确认宏 {$NCM.URL}/{$NCM.TOKEN}'
    C['audit']('zabbix_enable', 'http-agent', {'auto_import': bool(auto_import)})
    return out


def _uuid(s):
    """生成 Zabbix 8 可接受的 UUIDv4（32 位 hex，version=4 + variant），用 md5 保证同名稳定"""
    h = hashlib.md5(('ncm-http-' + str(s)).encode()).hexdigest()
    return h[:12] + '4' + h[13:16] + '89ab'[int(h[16], 16) % 4] + h[17:32]


def zabbix_http_template(token=''):
    """生成 Zabbix HTTP agent 版模板（Zabbix 6.4+/7/8 导入格式）。
    数据全部通过 HTTP 从 NCM 平台拉取，不需要在 Zabbix 侧部署脚本或 UserParameter。"""
    base = '{$NCM.URL}'
    tok = '{$NCM.TOKEN}'
    TPL = 'NCM-Backup-HTTP'
    items = []
    deps = [
        ('ncm.http.alerts.24h', 'NCM: 近 24 小时告警数', '$.alerts_24h', 'WARNING', 'min(/%s/ncm.http.alerts.24h,5m)>20' % TPL, 'NCM: 近 24 小时告警较多'),
        ('ncm.http.archive.files', 'NCM: 归档文件数', '$.archive_files', None, '', ''),
        ('ncm.http.collection.bad', 'NCM: 采集失败设备数', '$.collection.bad', 'HIGH', 'last(/%s/ncm.http.collection.bad)>0' % TPL, 'NCM: 存在采集失败设备'),
        ('ncm.http.collection.ok', 'NCM: 采集正常设备数', '$.collection.ok', None, '', ''),
        ('ncm.http.collection.unknown', 'NCM: 未采集设备数', '$.collection.unknown', None, '', ''),
        ('ncm.http.devices', 'NCM: 设备总数', '$.devices', None, '', ''),
        ('ncm.http.git.head', 'NCM: 配置版本数', '$.git_head', None, '', ''),
        ('ncm.http.oxidized.up', 'NCM: Oxidized 服务可达', '$.oxidized_up', 'DISASTER', 'last(/%s/ncm.http.oxidized.up)=0' % TPL, 'NCM: Oxidized 采集服务不可达'),
        ('ncm.http.stale', 'NCM: 备份超期设备数', '$.stale', 'AVERAGE', 'last(/%s/ncm.http.stale)>0' % TPL, 'NCM: 存在备份超期设备'),
    ]
    for key, name, jp, prio, expr, tname in deps:
        it = {'uuid': _uuid(key), 'name': name, 'type': 'DEPENDENT', 'key': key,
              'history': '7d', 'trends': '90d',
              'preprocessing': [{'type': 'JSONPATH', 'parameters': [jp]}],
              'master_item': {'key': 'ncm.http.metrics'}}
        if expr:
            it['triggers'] = [{'uuid': _uuid(key + '-tr'), 'expression': expr,
                               'name': tname, 'priority': prio,
                               'description': '由 NCM 平台 HTTP 数据端点驱动'}]
        items.append(it)
    items.insert(0, {
        'uuid': _uuid('metrics'), 'name': 'NCM: 指标主项（HTTP JSON）',
        'type': 'HTTP_AGENT', 'key': 'ncm.http.metrics', 'history': '7d',
        'value_type': 'TEXT', 'delay': '1m',
        'url': base + '/api/zabbix/data?kind=metrics&token=' + tok,
        'description': '直接从 NCM 平台 HTTP 接口取完整指标，无需 Zabbix agent 脚本'})
    items.append({
        'uuid': _uuid('ping'), 'name': 'NCM: 平台可用性',
        'type': 'HTTP_AGENT', 'key': 'ncm.http.ping', 'history': '7d', 'trends': '90d',
        'delay': '1m', 'url': base + '/api/zabbix/data?kind=ping&token=' + tok,
        'triggers': [{'uuid': _uuid('ping-tr'), 'expression': 'last(/%s/ncm.http.ping)=0' % TPL,
                      'name': 'NCM: 备份平台不可用', 'priority': 'DISASTER'}]})
    return {
        'zabbix_export': {
            'version': '8.0',
            'template_groups': [{'uuid': _uuid('group'), 'name': 'Templates/Network devices'}],
            'templates': [{
                'uuid': _uuid('template'), 'template': TPL,
                'name': 'NCM 备份平台监控（HTTP 数据面）',
                'description': '由 NCM 备份平台直接提供监控数据；启用平台 Zabbix 监控后导入本模板即可使用，'
                               '无需在 Zabbix 服务器部署 UserParameter 或外部脚本。',
                'groups': [{'name': 'Templates/Network devices'}],
                'macros': [
                    {'macro': '{$NCM.URL}', 'value': 'http://' + (os.environ.get('NCM_PUBLIC_HOST', '').strip() or (request.host or 'localhost:8080')),
                     'description': 'NCM 平台地址（不含结尾斜杠）'},
                    {'macro': '{$NCM.TOKEN}', 'value': token or '',
                     'description': '平台 Zabbix 监控令牌，在系统配置 → Zabbix 监控中生成'},
                ],
                'items': items,
                'discovery_rules': [{
                    'uuid': _uuid('lld'), 'name': 'NCM: 设备自动发现（HTTP）',
                    'type': 'HTTP_AGENT', 'key': 'ncm.http.discovery', 'delay': '5m',
                    'url': base + '/api/zabbix/data?kind=discovery&token=' + tok,
                    'item_prototypes': [{
                        'uuid': _uuid('proto'), 'name': 'NCM: 设备 {#DEVNAME} 采集状态',
                        'type': 'HTTP_AGENT', 'key': 'ncm.http.device[{#DEVNAME}]',
                        'history': '7d', 'trends': '90d', 'delay': '1m',
                        'url': base + '/api/zabbix/data?kind=device&name={#DEVNAME}&token=' + tok,
                        'description': '0=未采集 1=正常 2=失败',
                        'valuemap': {'name': 'NCM 采集状态'},
                        'trigger_prototypes': [{
                            'uuid': _uuid('proto-tr'),
                            'expression': 'last(/%s/ncm.http.device[{#DEVNAME}])=2' % TPL,
                            'name': 'NCM: 设备 {#DEVNAME} 采集失败', 'priority': 'HIGH'}],
                    }],
                }],
                'valuemaps': [{
                    'uuid': _uuid('valuemap'), 'name': 'NCM 采集状态',
                    'mappings': [{'value': '0', 'newvalue': '未采集'},
                                 {'value': '1', 'newvalue': '正常'},
                                 {'value': '2', 'newvalue': '失败'}],
                }],
            }],
        }
    }


def zabbix_import_template(tpl):
    """通过 Zabbix API configuration.import 直接导入模板（可选加速路径）。"""
    cfg = zabbix_cfg()
    url = cfg.get('api_url') or 'http://host.docker.internal/api_jsonrpc.php'
    user, pwd = cfg.get('api_user') or 'Admin', cfg.get('api_password') or 'zabbix'
    try:
        def call(method, params, tok=None):
            body = json.dumps({'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1}).encode()
            h = {'Content-Type': 'application/json-rpc'}
            if tok:
                h['Authorization'] = 'Bearer ' + tok
            req = urllib.request.Request(url, data=body, headers=h)
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode('utf-8'))
        r = call('user.login', {'username': user, 'password': pwd})
        tok = r.get('result')
        if not tok:
            return None, 'Zabbix API 登录失败：%s' % (r.get('error') or '无 result')
        rules = {'template_groups': {'createMissing': True},
                 'templates': {'createMissing': True, 'updateExisting': True},
                 'items': {'createMissing': True, 'updateExisting': True},
                 'discoveryRules': {'createMissing': True, 'updateExisting': True},
                 'triggers': {'createMissing': True, 'updateExisting': True},
                 'valueMaps': {'createMissing': True, 'updateExisting': True}}
        r = call('configuration.import', {'format': 'json',
                                          'source': json.dumps(tpl, ensure_ascii=False),
                                          'rules': rules}, tok)
        if r.get('error'):
            return None, '导入失败：%s' % str(r['error'])[:300]
        # 导入后自动关联到 Zabbix server 主机，实现「启用 + 导入模板即可用」
        linked = None
        try:
            h = call('host.get', {'output': ['hostid'], 'filter': {'host': ['Zabbix server']},
                                  'selectParentTemplates': ['templateid']}, tok)
            if h.get('result'):
                host = h['result'][0]
                tids = [{'templateid': x['templateid']} for x in (host.get('parentTemplates') or [])]
                n = call('template.get', {'output': ['templateid'],
                                          'filter': {'host': ['NCM-Backup-HTTP']}}, tok)
                if n.get('result') and n['result'][0]['templateid'] not in [x['templateid'] for x in tids]:
                    tids.append({'templateid': n['result'][0]['templateid']})
                u = call('host.update', {'hostid': host['hostid'], 'templates': tids}, tok)
                linked = 'Zabbix server' if u.get('result') else str(u.get('error'))[:120]
        except Exception as e:
            linked = '关联跳过：%s' % str(e)[:120]
        call('user.logout', {}, tok)
        return {'ok': True, 'template': 'NCM-Backup-HTTP', 'api': url,
                'linked_host': linked, 'linked': linked == 'Zabbix server'}, ''
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, str(e)[:200])


# ============================================================
# AI 模型自动加载
# ============================================================
def ai_models(endpoint='', api_key='', timeout=10):
    endpoint = (endpoint or '').rstrip('/')
    if not endpoint:
        return None, '未填写 OpenAI 兼容 endpoint'
    url = endpoint + '/models'
    if not url.startswith('http'):
        return None, 'endpoint 需以 http:// 或 https:// 开头'
    req = urllib.request.Request(url, headers={
        'Authorization': 'Bearer ' + (api_key or ''),
        'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=max(3, min(int(timeout or 10), 60))) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        rows = d.get('data') if isinstance(d, dict) else d
        out = []
        for x in rows or []:
            if isinstance(x, dict) and x.get('id'):
                out.append({'id': str(x['id']), 'owned_by': str(x.get('owned_by') or ''),
                            'created': x.get('created') or ''})
            elif isinstance(x, str):
                out.append({'id': x, 'owned_by': '', 'created': ''})
        return {'models': out, 'total': len(out), 'endpoint': endpoint}, ''
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, str(e)[:200])


# ============================================================
# 数据存储：备份 / 恢复
# ============================================================
def db_backup_zip():
    """把 SQLite 一致性快照 + 关键清单/配置冷备打成 ZIP。"""
    snap = db_path() + '.export-tmp'
    try:
        db_snapshot(snap)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            z.write(snap, 'ncm.db')
            for key in ('router.db', 'groups.json', 'device_groups.json',
                        'roles.json', 'system_config.json', 'users.json', 'config'):
                p = os.path.join(_conf_dir(), key)
                if os.path.isfile(p):
                    z.write(p, key)
            z.writestr('manifest.json', json.dumps({
                'product': 'NCM 备份平台', 'version': C.get('VERSION', '1.2.0'),
                'created': _now(), 'db': 'ncm.db',
                'note': '恢复时以 ncm.db 为主；其余文件为冷备镜像'}, ensure_ascii=False, indent=2))
        return buf.getvalue(), ''
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, str(e)[:200])
    finally:
        try:
            os.remove(snap)
        except Exception:
            pass


def db_restore(content):
    """从备份 ZIP 恢复：先给当前库留一份 .bak，再整体替换并重放冷备文件。"""
    try:
        z = zipfile.ZipFile(io.BytesIO(content))
        names = z.namelist()
        if 'ncm.db' not in names:
            return None, '备份包里缺少 ncm.db'
        data = z.read('ncm.db')
        # 基本校验：SQLite 文件头
        if not data.startswith(b'SQLite format 3'):
            return None, 'ncm.db 不是有效的 SQLite 文件'
        probe = db_path() + '.restore-probe'
        with open(probe, 'wb') as f:
            f.write(data)
        try:
            con = sqlite3.connect(probe)
            n = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            con.close()
            if n < 3:
                raise ValueError('表数量异常')
        except Exception as e:
            os.remove(probe)
            return None, '数据库校验失败：%s' % e
        bak = db_path() + '.bak-' + datetime.now().strftime('%Y%m%d-%H%M%S')
        try:
            shutil.copy2(db_path(), bak)
        except Exception:
            pass
        # WAL / SHM 需一并清理，否则旧 WAL 会污染新库
        for suf in ('-wal', '-shm'):
            try:
                os.remove(db_path() + suf)
            except Exception:
                pass
        os.replace(probe, db_path())
        for key in ('groups.json', 'device_groups.json', 'roles.json',
                    'system_config.json', 'users.json', 'router.db', 'config'):
            if key in names:
                try:
                    p = os.path.join(_conf_dir(), key)
                    with open(p + '.tmp', 'wb') as f:
                        f.write(z.read(key))
                    os.replace(p + '.tmp', p)
                except Exception:
                    pass
        return {'ok': True, 'backup': os.path.basename(bak),
                'size': len(data), 'files': [x for x in names if x != 'manifest.json']}, ''
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, str(e)[:200])


# ============================================================
# Zabbix 风格主机克隆（预填源主机全属性，可逐字段修改）
# ============================================================
def clone_devices(source, rows, dry_run=False):
    src = next((d for d in C['read_devices']() if d['name'] == source), None)
    if not src:
        return None, '源设备不存在'
    if not isinstance(rows, list) or not rows:
        return None, '没有待克隆的主机'
    devices = C['read_devices']()
    existing = {d['name'] for d in devices}
    out = []
    for r in rows[:50]:
        name = str(r.get('name') or '').strip()
        ip = str(r.get('ip') or '').strip()
        ok, err = C['validate_device'](name, ip, r.get('model') or src['model'],
                                       r.get('group') or src['group'], devices, ignore_name=None)
        if name in existing:
            ok, err = False, '设备名已存在'
        if any(x['name'] == name for x in out):
            ok, err = False, '本次生成中有重名'
        out.append({'name': name, 'ip': ip, 'model': r.get('model') or src['model'],
                    'group': r.get('group') or src['group'], 'bgroup': r.get('bgroup') or '',
                    'gid': r.get('gid') or '', 'status': 'ok' if ok and not err else 'fail',
                    'checks': err or '名称 / IP / 模型 / 账号组校验通过', 'source': source})
    if dry_run:
        return {'rows': out, 'source': src, 'ok_count': sum(1 for x in out if x['status'] == 'ok')}, ''
    good = [x for x in out if x['status'] == 'ok']
    if not good:
        return {'rows': out, 'added': [], 'reloaded': False}, ''
    # 复用 ncm_ext2 的提交逻辑（包含 router.db 写入与 oxidized reload）
    try:
        res, added, reloaded = C['ncm_ext2']._commit_rows(good)
    except Exception as e:
        return None, '写入失败：%s' % e
    # 归入分组
    if res:
        for r in good:
            if r.get('gid'):
                try:
                    mp = C['load_device_groups']()
                    mp[r['name']] = r['gid']
                    C['save_device_groups'](mp)
                except Exception:
                    pass
    C['audit']('device_clone', source, {'count': len(added), 'style': 'zabbix'})
    return {'rows': out, 'added': added, 'reloaded': reloaded, 'results': res}, ''


# ============================================================
# 路由注册
# ============================================================
def init(app, ctx):
    global C
    C = ctx
    auth = lambda f: C['require_auth'](f)
    admin = lambda f: C['require_admin'](f)

    def perm(p):
        def deco(f):
            @wraps(f)
            @auth
            def w(*a, **k):
                u = C['current_user']() or {}
                if u.get('role') == 'admin' or p in (u.get('permissions') or []):
                    return f(*a, **k)
                return jsonify({'ok': False, 'error': '缺少权限：' + p}), 403
            return w
        return deco

    # ---- 统一存储状态（给系统配置-数据存储页用）----
    @app.route('/api/system/storage')
    @admin
    def _x3_storage():
        con = _con()
        try:
            users = con.execute('SELECT count(*) FROM users').fetchone()[0]
            ldap_users = con.execute("SELECT count(*) FROM users WHERE source='ldap'").fetchone()[0]
            docs = {}
            for k in JSON_KEYS:
                row = con.execute("SELECT v FROM kv WHERE k=?", ('json:' + k,)).fetchone()
                docs[k] = {'in_db': bool(row), 'bytes': len(row['v']) if row else 0}
        finally:
            con.close()
        return jsonify({'ok': True, 'db': db_path(), 'users': users, 'ldap_users': ldap_users,
                        'documents': docs, 'json_keys': list(JSON_KEYS),
                        'note': '主存储 SQLite；同名 JSON 文件为冷备镜像，供宿主机脚本读取'})

    # ---- 2. LDAP 示例 / 域用户 / 导入 ----
    @app.route('/api/system/ldap/example')
    @admin
    def _x3_ldap_example():
        return jsonify({'ok': True, 'example': AD_EXAMPLE, 'notes': AD_EXAMPLE_DOC,
                        'roles': C['ncm_ext2'].load_roles() if C.get('ncm_ext2') else {}})

    @app.route('/api/system/ldap/users', methods=['POST'])
    @admin
    def _x3_ldap_users():
        d = request.get_json(silent=True) or {}
        patch = d.get('ldap') or {}
        cfg = C['load_config']()
        merged = dict(cfg.get('ldap') or {})
        merged.update({k: v for k, v in patch.items() if k in merged or k in AD_EXAMPLE})
        out, err = ldap_search_users(merged, d.get('keyword', ''), d.get('limit', 200))
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        local = {u['username'] for u in load_users()}
        for x in out['users']:
            x['imported'] = x['username'] in local
        return jsonify(dict(out, ok=True))

    @app.route('/api/system/ldap/import', methods=['POST'])
    @admin
    def _x3_ldap_import():
        d = request.get_json(silent=True) or {}
        r = ldap_import_users(d.get('users') or [], d.get('default_role') or 'auditor',
                              bool(d.get('overwrite')))
        C['audit']('ldap_user_import', 'users', {'added': len(r['added']), 'role': r['role']})
        return jsonify(dict(r, ok=True,
                            message='新增 %d 个、更新 %d 个、跳过 %d 个；请在账号列表中手动授权'
                                    % (len(r['added']), len(r['updated']), len(r['skipped']))))

    # ---- 3. Zabbix 数据面 ----
    @app.route('/api/zabbix/data')
    def _x3_zbx_data():
        cfg = zabbix_cfg()
        ok, err = _zbx_token_ok(cfg)
        if not ok:
            return jsonify({'ok': False, 'error': err}), 403
        kind = request.args.get('kind', 'metrics')
        data = zabbix_data(kind, request.args.get('name', ''))
        if isinstance(data, str):
            return Response(data, content_type='text/plain; charset=utf-8')
        return Response(json.dumps(data, ensure_ascii=False),
                        content_type='application/json; charset=utf-8')

    @app.route('/api/zabbix/enable', methods=['POST'])
    @admin
    def _x3_zbx_enable():
        d = request.get_json(silent=True) or {}
        return jsonify(zabbix_enable(bool(d.get('auto_import'))))

    @app.route('/api/zabbix/http-template')
    @auth
    def _x3_zbx_tpl():
        tpl = zabbix_http_template(zabbix_cfg().get('token') or '')
        body = json.dumps(tpl, ensure_ascii=False, indent=2).encode('utf-8')
        C['audit']('zabbix_template_download', 'NCM-Backup-HTTP', {'type': 'http_agent'})
        return Response(body, content_type='application/json; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="zabbix_template_http.json"'})

    @app.route('/api/zabbix/import', methods=['POST'])
    @admin
    def _x3_zbx_import():
        tpl = zabbix_http_template(zabbix_cfg().get('token') or '')
        r, err = zabbix_import_template(tpl)
        if err:
            return jsonify({'ok': False, 'error': err,
                            'hint': '可改用手动导入：下载模板后在 Zabbix 前端 配置 → 模板 → 导入'}), 400
        C['audit']('zabbix_template_import', 'NCM-Backup-HTTP')
        return jsonify(r)

    # ---- 5. AI 模型 ----
    @app.route('/api/ai/models', methods=['POST'])
    @admin
    def _x3_ai_models():
        d = request.get_json(silent=True) or {}
        cfg = C['load_config']()
        ai = cfg.get('ai') or {}
        endpoint = d.get('endpoint') or ai.get('endpoint') or ''
        key = d.get('api_key') or ai.get('api_key') or ''
        if key == '***':
            key = ''
        out, err = ai_models(endpoint, key, d.get('timeout') or 10)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        return jsonify(dict(out, ok=True, selected=ai.get('models') or []))

    @app.route('/api/ai/models', methods=['PUT'])
    @admin
    def _x3_ai_models_save():
        d = request.get_json(silent=True) or {}
        models = [str(x) for x in (d.get('models') or [])][:30]
        cfg = C['load_config']()
        cfg.setdefault('ai', {})['models'] = models
        if models and (d.get('primary') in models or not cfg['ai'].get('model')):
            cfg['ai']['model'] = d.get('primary') or models[0]
        cfg['version'] = int(cfg.get('version', 1)) + 1
        C['save_config'](cfg)
        C['audit']('ai_models_update', 'ai', {'models': models})
        return jsonify({'ok': True, 'models': models, 'primary': cfg['ai'].get('model')})

    # ---- 7. 数据存储备份 / 恢复 ----
    @app.route('/api/system/db/backup')
    @admin
    def _x3_db_backup():
        body, err = db_backup_zip()
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        C['audit']('db_backup', 'ncm.db', {'bytes': len(body)})
        fn = 'NCM数据备份_%s.zip' % datetime.now().strftime('%Y%m%d_%H%M%S')
        return Response(body, content_type='application/zip',
                        headers={'Content-Disposition': "attachment; filename*=UTF-8''" +
                                 urllib.parse.quote(fn)})

    @app.route('/api/system/db/restore', methods=['POST'])
    @admin
    def _x3_db_restore():
        d = request.get_json(silent=True) or {}
        try:
            content = base64.b64decode(d.get('content_b64') or '')
        except Exception:
            return jsonify({'ok': False, 'error': '备份内容不是合法的 base64'}), 400
        if not content or len(content) > 200 * 1024 * 1024:
            return jsonify({'ok': False, 'error': '备份内容为空或超过 200 MB'}), 400
        r, err = db_restore(content)
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        C['audit']('db_restore', 'ncm.db', {'files': len(r['files']), 'backup': r['backup']})
        return jsonify(dict(r, ok=True, message='恢复完成，建议刷新页面重新登录'))

    # ---- 10. Zabbix 风格主机克隆 ----
    @app.route('/api/devices/clone_one', methods=['POST'])
    @perm('device_edit')
    def _x3_clone_one():
        d = request.get_json(silent=True) or {}
        out, err = clone_devices(d.get('source', ''), d.get('rows') or [], bool(d.get('dry_run')))
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        return jsonify(dict(out, ok=True))

    print('[ncm_ext3] v1.2.0 扩展已加载（统一存储/Zabbix数据面/AI模型/备份恢复/克隆）')

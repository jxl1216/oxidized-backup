#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NCM 扩展模块 v2：清单导入 / 批量与克隆 / 角色与 LDAP / Syslog / 配置导出 /
Zabbix 配置下载 / 报表统计 / FTP 异地备份

设计原则：
  * 只依赖 Python 标准库（zipfile+ElementTree 解析 xlsx、ftplib、socket、
    csv、zipfile），不引入 openpyxl / ldap3 之外的强依赖；LDAP 使用 ldap3
    （纯 Python，清华源可装），缺失时自动降级为「仅本地账号」并给出提示
  * 不改动 Oxidized 的 router.db 4 列格式与 Git 仓库语义
  * 所有新接口统一走主程序的 require_auth / require_admin
  * 任何外部 IO（FTP / Syslog / LDAP / Zabbix）都带超时且吞掉异常，绝不影响主业务
"""
import os
import io
import re
import csv
import json
import time
import glob
import base64
import zipfile
import socket
import ftplib
import hashlib
import sqlite3
import tempfile
import threading
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from functools import wraps

from flask import request, jsonify, Response

C = {}
_started = False
_flock = threading.Lock()

NS_MAIN = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
NS_REL = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
NS_PKGREL = '{http://schemas.openxmlformats.org/package/2006/relationships}'

# 导入表头别名：中文 / 英文 / 常见简写 -> 标准字段
HEADER_ALIAS = {
    'name': ['设备名', '设备名称', '主机名', '主机名称', 'name', 'hostname', 'host', 'device', 'devicename', 'sysname'],
    'ip': ['管理ip', '管理地址', 'ip地址', 'ip', 'address', 'mgmt', 'management ip', 'hostip'],
    'model': ['型号', '模型', '厂商型号', '设备型号', 'model', 'os', 'type'],
    'group': ['账号组', '认证组', '登录组', '凭据组', 'group', 'credentials', 'authgroup'],
    'bgroup': ['设备组', '分组', '分组路径', '所属分组', '部门', 'bgroup', 'path', 'site'],
    'note': ['备注', '说明', 'note', 'comment', 'description'],
}

PERMISSIONS = [
    ('device_view', '查看设备'), ('device_edit', '新增/修改/删除/克隆/导入设备'),
    ('config_view', '查看配置与版本对比'), ('config_export', '导出配置文本'),
    ('archive_view', '查看版本归档'), ('archive_cleanup', '清理归档'),
    ('monitor_view', '查看系统状态/告警/报表'), ('monitor_run', '手动巡检'),
    ('ai_view', '查看 AI 分析'), ('ai_run', '执行 AI 分析'),
    ('audit_view', '查看操作审计'), ('audit_export', '导出审计'),
    ('system_config', '修改系统配置'), ('user_manage', '管理账号与角色'),
]

DEFAULT_ROLES = {
    'admin': {'label': '管理员', 'permissions': [p[0] for p in PERMISSIONS],
              'builtin': True, 'note': '内置超级管理员，拥有全部权限，不可删除'},
    'operator': {'label': '运维工程师', 'permissions': [
        'device_view', 'device_edit', 'config_view', 'config_export', 'archive_view',
        'monitor_view', 'monitor_run', 'ai_view', 'ai_run', 'audit_view'],
        'builtin': True, 'note': '可维护设备清单、查看与导出配置、执行巡检与分析'},
    'user': {'label': '普通用户', 'permissions': [
        'device_view', 'config_view', 'config_export', 'archive_view', 'monitor_view', 'audit_view'],
        'builtin': True, 'note': '只读查看设备、配置、归档、状态与审计'},
    'auditor': {'label': '审计员', 'permissions': [
        'device_view', 'config_view', 'archive_view', 'monitor_view', 'ai_view',
        'audit_view', 'audit_export'],
        'builtin': True, 'note': '只读 + 导出审计，适合合规审计岗位'},
}

EXPORT_ENCODINGS = [
    {'id': 'utf-8', 'label': 'UTF-8（推荐，无 BOM）'},
    {'id': 'utf-8-bom', 'label': 'UTF-8 with BOM（Excel 直接打开不乱码）'},
    {'id': 'gbk', 'label': 'GBK（老旧 Windows / 超级终端）'},
    {'id': 'gb18030', 'label': 'GB18030（GBK 超集，兼容生僻字）'},
]


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _cfg():
    return C['load_config']()


def _db():
    return C['db']()


def _kv_get(key, default=None):
    try:
        con = _db()
        try:
            r = con.execute('SELECT value FROM kv WHERE key=?', (key,)).fetchone()
            return json.loads(r[0]) if r else default
        finally:
            con.close()
    except Exception:
        return default


def _kv_set(key, value):
    try:
        con = _db()
        try:
            con.execute('INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)',
                        (key, json.dumps(value, ensure_ascii=False)))
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


def _jdump(obj):
    return json.dumps(obj, ensure_ascii=False)


def _safe_name(s):
    """用于下载文件名，去掉路径与非法字符"""
    return re.sub(r'[^A-Za-z0-9._@#+()-]', '_', str(s or ''))[:80] or 'export'


def _attachment(filename, body, mimetype='application/octet-stream'):
    """中文文件名用 RFC 5987 filename* 编码，避免各浏览器乱码"""
    r = Response(body, content_type=mimetype)
    r.headers['Content-Disposition'] = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
        _safe_name(filename), urllib.parse.quote(str(filename), safe=''))
    r.headers['X-Content-Type-Options'] = 'nosniff'
    return r


# ============================================================
# 1. 清单导入：CSV / Excel 解析、备份可用性检查、选择导入
# ============================================================

def _decode_bytes(raw):
    """编码嗅探：UTF-8 BOM / UTF-8 / GB18030（兼容 GBK）/ Latin-1 兜底"""
    if raw.startswith(b'\xef\xbb\xbf'):
        return raw[3:].decode('utf-8', 'replace'), 'UTF-8 BOM'
    for enc in ('utf-8', 'gb18030'):
        try:
            return raw.decode(enc), ('UTF-8' if enc == 'utf-8' else 'GB18030/GBK')
        except UnicodeDecodeError:
            continue
    return raw.decode('latin-1', 'replace'), 'Latin-1（可能有乱码）'


def _xlsx_shared(z):
    out = []
    try:
        root = ET.fromstring(z.read('xl/sharedStrings.xml'))
        for si in root.findall(NS_MAIN + 'si'):
            out.append(''.join(t.text or '' for t in si.iter(NS_MAIN + 't')))
    except Exception:
        pass
    return out


def _xlsx_sheets(z):
    """返回 [(sheet名, 文件路径)]，按 workbook.xml 顺序"""
    try:
        wb = ET.fromstring(z.read('xl/workbook.xml'))
        rels = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        mp = {r.get('Id'): r.get('Target') for r in rels.findall(NS_PKGREL + 'Relationship')}
        out = []
        for sh in wb.find(NS_MAIN + 'sheets'):
            rid = sh.get(NS_REL + 'id')
            t = mp.get(rid, '')
            path = t if t.startswith('xl/') else 'xl/' + t.lstrip('/')
            out.append((sh.get('name') or 'Sheet', path))
        return out
    except Exception:
        return [('Sheet1', 'xl/worksheets/sheet1.xml')]


def _col_index(ref):
    m = re.match(r'([A-Z]+)', str(ref or ''))
    if not m:
        return 0
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _xlsx_rows(z, path, shared):
    root = ET.fromstring(z.read(path))
    rows = []
    for row in root.iter(NS_MAIN + 'row'):
        cells = {}
        for c in row.findall(NS_MAIN + 'c'):
            idx = _col_index(c.get('r'))
            t = c.get('t')
            v = c.find(NS_MAIN + 'v')
            if t == 'inlineStr':
                is_ = c.find(NS_MAIN + 'is')
                val = ''.join(x.text or '' for x in is_.iter(NS_MAIN + 't')) if is_ is not None else ''
            elif v is None:
                val = ''
            elif t == 's':
                try:
                    val = shared[int(v.text)]
                except Exception:
                    val = ''
            else:
                val = v.text or ''
            cells[idx] = str(val).strip()
        width = max(cells) + 1 if cells else 0
        rows.append([cells.get(i, '') for i in range(width)])
    return rows


def _table_from_rows(rows):
    """识别表头行，返回 (列名数组, 数据行数组, 字段映射)"""
    rows = [r for r in rows if any(str(x).strip() for x in r)]
    if not rows:
        return [], [], {}
    header_idx, mapping, best = 0, {}, -1
    for i, r in enumerate(rows[:8]):
        m = {}
        for j, cell in enumerate(r):
            key = re.sub(r'\s+', '', str(cell).strip().lower())
            for field, aliases in HEADER_ALIAS.items():
                if field not in m and key in [a.lower() for a in aliases]:
                    m[j] = field
        score = len(set(m.values()))
        if score > best:
            best, header_idx, mapping = score, i, m
    if best < 2:
        # 没有可识别表头：按 设备名,IP,模型,账号组[,分组路径] 的位置解析
        return (['设备名', '管理IP', '模型', '账号组', '分组路径'], rows,
                {0: 'name', 1: 'ip', 2: 'model', 3: 'group', 4: 'bgroup'})
    cols = [str(x).strip() for x in rows[header_idx]]
    return cols, rows[header_idx + 1:], mapping


def _parse_table(filename, content_b64):
    """返回 (rows, columns, meta)"""
    fn = (filename or '').lower()
    meta = {'filename': filename, 'encoding': '', 'sheet': '', 'header': 'auto'}
    if fn.endswith(('.xlsx', '.xlsm')):
        raw = base64.b64decode(content_b64.split(',')[-1])
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            shared = _xlsx_shared(z)
            sheets = _xlsx_sheets(z)
            meta['sheet'] = sheets[0][0] if sheets else ''
            rows = _xlsx_rows(z, sheets[0][1], shared) if sheets else []
        meta['encoding'] = 'OOXML (xlsx)'
    elif fn.endswith('.xls'):
        raise ValueError('旧版 .xls（BIFF）不受支持，请另存为 .xlsx 或 .csv')
    else:
        raw = base64.b64decode(content_b64.split(',')[-1])
        text, enc = _decode_bytes(raw)
        meta['encoding'] = enc
        delim = ',' if (fn.endswith('.csv') or text.count(',') >= text.count('\t')) else '\t'
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    cols, data, mapping = _table_from_rows(rows)
    out = []
    for r in data:
        item = {'name': '', 'ip': '', 'model': '', 'group': '', 'bgroup': '', 'note': '', 'checked': True}
        for j, field in mapping.items():
            if field in item and j < len(r):
                item[field] = str(r[j]).strip()
        if not any(item[k] for k in ('name', 'ip', 'model', 'group', 'bgroup')):
            continue
        out.append(item)
    meta['columns'] = cols
    meta['mapping'] = {str(k): v for k, v in mapping.items()}
    meta['total'] = len(out)
    return out, cols, meta


def _probe(ip, port=22, timeout=0.6):
    """轻量 TCP 探测：只判断管理端口是否可连，不登录、不发任何数据"""
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True, 'TCP/%s 可达' % port
    except Exception as e:
        return False, 'TCP/%s 不可达（%s）' % (port, type(e).__name__)


def _oxidized_reachable():
    try:
        url = C.get('OXIDIZED_URL', '') + '/nodes.json'
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def _account_groups():
    """从 oxidized config 里读出已配置的账号组（有用户名/密码才算可用）"""
    try:
        with open(os.path.join(C['CONFIG_DIR'], 'config'), 'r', encoding='utf-8') as f:
            txt = f.read()
        m = re.search(r'^groups:[ \t]*\n((?:[ \t]+.*\n|\n)*)', txt, re.M)
        if not m:
            return set()
        return set(re.findall(r'^\s{2}([A-Za-z0-9_-]+):\s*$', m.group(1), re.M))
    except Exception:
        return set()


def check_rows(rows, probe=False, probe_port=22):
    """备份可用性检查：返回带 checks/status 的行；fail 的行默认不勾选"""
    cfg = _cfg()
    imp = cfg.get('import', {})
    devices = C['read_devices']()
    existing_names = {d['name'] for d in devices}
    existing_ips = {d['ip'] for d in devices}
    models = C.get('MODELS', [])
    groups = C.get('GROUPS', [])
    acct = _account_groups()
    ox_ok = _oxidized_reachable() if imp.get('check_oxidized', True) else True
    seen_n, seen_i = set(), set()
    out = []
    for r in rows:
        name = str(r.get('name') or '').strip()
        ip = str(r.get('ip') or '').strip()
        model = str(r.get('model') or '').strip()
        group = str(r.get('group') or '').strip()
        bgroup = str(r.get('bgroup') or '').strip()
        checks = []

        def add(key, label, ok, detail_ok, detail_bad, warn=False):
            checks.append({'key': key, 'label': label,
                           'status': ('warn' if warn and not ok else ('pass' if ok else 'fail')),
                           'detail': detail_ok if ok else detail_bad})

        add('name', '设备名格式', bool(C['NAME_RE'].match(name)),
            '合法', '只能是字母/数字 . _ - @ # + ( )，且以字母数字开头')
        add('ip', '管理 IP 格式', bool(C['IP_RE'].match(ip)) and all(int(x) <= 255 for x in ip.split('.')) if C['IP_RE'].match(ip) else False,
            '合法', '不是合法的 IPv4 地址')
        add('name_dup', '设备名不重复',
            name not in existing_names and name not in seen_n,
            '未占用', '与现有清单或本批次重复', warn=True)
        add('ip_dup', '管理 IP 不重复',
            ip not in existing_ips and ip not in seen_i,
            '未占用', '与现有清单或本批次重复', warn=True)
        add('model', '采集模型已支持', model in models,
            model or '空', '不在支持列表：' + ', '.join(models))
        add('group', '账号组有效', group in groups,
            group or '空', '不在可选账号组：' + ', '.join(groups))
        if acct:
            add('credential', '账号组凭据已配置', not group or group in acct,
                '已在 oxidized config 的 groups 中定义', 'config 的 groups 中缺少该账号组，采集会失败', warn=True)
        add('oxidized', 'Oxidized 服务在线', ox_ok, 'REST 可达', 'REST 不可达，导入后不会自动重载')
        if bgroup:
            add('bgroup', '分组路径合法', not re.search(r'[:/"\'<>\r\n]', ''.join(bgroup.split('/'))),
                bgroup, '分组层级不能含 : / 引号等字符', warn=True)
        if probe and C['IP_RE'].match(ip):
            ok, msg = _probe(ip, probe_port)
            add('reachable', '设备端口探测', ok, msg, msg, warn=True)

        fails = [x for x in checks if x['status'] == 'fail']
        warns = [x for x in checks if x['status'] == 'warn']
        status = 'fail' if fails else ('warn' if warns else 'pass')
        item = dict(r)
        item.update({'name': name, 'ip': ip, 'model': model, 'group': group, 'bgroup': bgroup,
                     'checks': checks, 'status': status,
                     'checked': bool(r.get('checked', True)) and status != 'fail'})
        seen_n.add(name); seen_i.add(ip)
        out.append(item)
    return out


def _commit_rows(rows, gid='', dedup='skip'):
    """把勾选的行写入 router.db；返回逐条结果"""
    results = []
    with C['lock']:
        devices = C['read_devices']()
        for r in rows:
            name = str(r.get('name') or '').strip()
            ok, err = C['validate_device'](name, r.get('ip', ''), r.get('model', ''),
                                           r.get('group', ''), devices)
            if not ok:
                if '已存在' in err and dedup == 'overwrite':
                    hit = next((d for d in devices if d['name'] == name), None)
                    if hit:
                        hit.update({'ip': r['ip'], 'model': r['model'], 'group': r['group']})
                        results.append({'name': name, 'status': 'updated', 'reason': '已覆盖更新'})
                        continue
                results.append({'name': name or '(空)', 'status': 'failed', 'reason': err})
                continue
            devices.append({'name': name, 'ip': r['ip'], 'model': r['model'], 'group': r['group']})
            results.append({'name': name, 'status': 'added', 'reason': '导入成功'})
        added = [x['name'] for x in results if x['status'] in ('added', 'updated')]
        if added:
            C['write_devices'](devices)
    # 分组归属
    if added:
        assigned = C['load_device_groups']()
        for r in rows:
            n = str(r.get('name') or '').strip()
            if n not in added:
                continue
            path = str(r.get('bgroup') or '').strip()
            target = ''
            if path:
                target, created = C['ensure_group_path'](path)
                if created < 0:
                    target = ''
            elif gid:
                target = gid
            if target:
                assigned[n] = target
        C['save_device_groups'](assigned)
    reloaded = C['trigger_reload']() if added else True
    return results, added, reloaded


# ============================================================
# 2. 批量操作 / 主机克隆
# ============================================================

def _batch_devices(names, action, value=''):
    results = []
    with C['lock']:
        devices = C['read_devices']()
        by_name = {d['name']: d for d in devices}
        changed = False
        if action == 'delete':
            for n in names:
                if n not in by_name:
                    results.append({'name': n, 'status': 'failed', 'reason': '设备不存在'})
                    continue
                del by_name[n]
                results.append({'name': n, 'status': 'deleted', 'reason': '已删除'})
                changed = True
            if changed:
                C['write_devices'](list(by_name.values()))
                assigned = C['load_device_groups']()
                for n in names:
                    assigned.pop(n, None)
                C['save_device_groups'](assigned)
        else:
            key = {'set_model': 'model', 'set_account_group': 'group', 'set_ip': 'ip'}.get(action)
            if not key:
                return None, '不支持的批量操作'
            for n in names:
                d = by_name.get(n)
                if not d:
                    results.append({'name': n, 'status': 'failed', 'reason': '设备不存在'})
                    continue
                if key == 'model' and value not in C.get('MODELS', []):
                    results.append({'name': n, 'status': 'failed', 'reason': '模型不合法'})
                    continue
                if key == 'group' and value not in C.get('GROUPS', []):
                    results.append({'name': n, 'status': 'failed', 'reason': '账号组不合法'})
                    continue
                d[key] = value
                results.append({'name': n, 'status': 'updated', 'reason': '已更新 ' + key})
                changed = True
            if changed:
                C['write_devices'](list(by_name.values()))
        if action == 'set_group':
            gid = str(value or '').strip()
            if gid and not any(g['id'] == gid for g in C['load_groups']()):
                return None, '分组不存在'
            assigned = C['load_device_groups']()
            for n in names:
                if gid:
                    assigned[n] = gid
                else:
                    assigned.pop(n, None)
                results.append({'name': n, 'status': 'updated', 'reason': '已调整分组'})
            C['save_device_groups'](assigned)
    reloaded = C['trigger_reload']() if any(x['status'] in ('deleted', 'updated') for x in results) else True
    return {'results': results, 'reloaded': reloaded}, ''


def _clone_rows(source, count, pattern, ip_start, step=1, gid='', dry_run=False):
    """按模板批量克隆：{n} / {i} 占位，IP 从 ip_start 起按 step 递增"""
    src = next((d for d in C['read_devices']() if d['name'] == source), None)
    if not src:
        return None, '源设备不存在'
    try:
        count = max(1, min(int(count), 200))
        step = max(1, min(int(step), 255))
    except Exception:
        return None, '数量或步长不合法'
    base_parts = [int(x) for x in str(ip_start or '').split('.')]
    if len(base_parts) != 4 or any(x < 0 or x > 255 for x in base_parts):
        return None, '起始 IP 不合法'
    if not pattern:
        pattern = source + '-{n}'
    rows, used = [], 0
    existing = {d['name'] for d in C['read_devices']()}
    for k in range(count):
        for _ in range(500):
            n = used + 1
            name = str(pattern).replace('{n}', str(n)).replace('{i}', str(k + 1)).replace('{src}', source)
            val = base_parts[3] + used * step
            carry, octs = val, base_parts[:3]
            while carry > 255:
                carry -= 256
                octs = [octs[0], octs[1], octs[2] + 1]
                if octs[2] > 255:
                    octs = [octs[0], octs[1] + 1, 0]
                if octs[1] > 255:
                    octs = [octs[0] + 1, 0, 0]
                if octs[0] > 255:
                    return None, 'IP 递增溢出'
            ip = '.'.join(str(x) for x in octs + [carry])
            used += 1
            if name not in existing and name not in [r['name'] for r in rows]:
                break
        else:
            return None, '无法生成足够的不重复设备名'
        rows.append({'name': name, 'ip': ip, 'model': src['model'], 'group': src['group'],
                     'bgroup': '', 'checked': True, 'note': '克隆自 ' + source})
    if dry_run:
        return {'rows': check_rows(rows, probe=False), 'source': src}, ''
    results, added, reloaded = _commit_rows(rows, gid=gid)
    return {'results': results, 'added': added, 'reloaded': reloaded, 'rows': rows}, ''


# ============================================================
# 4. 角色配置 / LDAP-AD 登录
# ============================================================

ROLES_FILE_KEY = 'roles.json'


def load_roles():
    p = os.path.join(C['CONFIG_DIR'], ROLES_FILE_KEY)
    try:
        if C.get('kv_json_get'):
            d = C['kv_json_get'](ROLES_FILE_KEY, None)
            if d is not None:
                return _merge_roles(DEFAULT_ROLES, d)
        with open(p, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and d:
            # 内置角色始终存在，避免误删导致 admin 无权登录
            return _deep_merge_roles(json.loads(_jdump(DEFAULT_ROLES)), d)
    except Exception:
        pass
    return json.loads(_jdump(DEFAULT_ROLES))


def _merge_roles(base, patch):
    """kv 文档可能是完整角色对象，也可能是 {"roles": {...}}"""
    if isinstance(patch, dict) and isinstance(patch.get('roles'), dict):
        patch = patch['roles']
    return _deep_merge_roles(base, patch)


def _deep_merge_roles(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = dict(out[k]); out[k].update(v)
        else:
            out[k] = v
    return out


def save_roles(roles):
    if C.get('kv_json_set'):
        try:
            return C['kv_json_set'](ROLES_FILE_KEY, roles)
        except Exception:
            pass
    p = os.path.join(C['CONFIG_DIR'], ROLES_FILE_KEY)
    tmp = p + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(roles, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, p)


def permissions_of(role):
    r = load_roles().get(role, {})
    return list(r.get('permissions') or [])


def ldap_available():
    try:
        import ldap3  # noqa
        return True, ldap3.__version__
    except Exception:
        return False, ''


def ldap_authenticate(username, password):
    """LDAP/AD 认证。返回 (ok, role, display, message)"""
    cfg = _cfg().get('ldap', {})
    if not cfg.get('enabled'):
        return False, '', '', 'LDAP 未启用'
    ok, _ = ldap_available()
    if not ok:
        return False, '', '', '服务端未安装 ldap3，LDAP 登录不可用'
    if not username or not password:
        return False, '', '', '账号或密码为空'
    try:
        from ldap3 import Server, Connection, Tls, ALL, SUBTREE
        import ssl
        tls = None
        if cfg.get('use_ssl') or cfg.get('start_tls'):
            tls = Tls(validate=ssl.CERT_REQUIRED if cfg.get('verify_cert') else ssl.CERT_NONE)
        server = Server(cfg.get('host', ''), port=int(cfg.get('port', 389) or 389),
                        use_ssl=bool(cfg.get('use_ssl')), tls=tls, get_info=ALL,
                        connect_timeout=int(cfg.get('timeout', 8) or 8))
        # 两种模式：绑定 DN 搜索，或直接用用户输入拼 DN
        bind_dn = cfg.get('bind_dn') or ''
        bind_pw = cfg.get('bind_password') or ''
        user_dn_tpl = cfg.get('user_dn_template') or ''
        if bind_dn:
            con = Connection(server, user=bind_dn, password=bind_pw, auto_bind=True,
                             receive_timeout=int(cfg.get('timeout', 8) or 8))
            filt = str(cfg.get('user_filter') or '(sAMAccountName={username})').replace('{username}', _ldap_escape(username))
            attr_u = cfg.get('attr_username') or 'sAMAccountName'
            attr_d = cfg.get('attr_display') or 'displayName'
            attr_g = cfg.get('attr_group') or 'memberOf'
            con.search(cfg.get('base_dn') or '', filt, SUBTREE,
                       attributes=[attr_u, attr_d, attr_g, 'distinguishedName'])
            if not con.entries:
                con.unbind()
                return False, '', '', 'LDAP 中未找到该用户'
            e = con.entries[0]
            user_dn = str(e.entry_dn)
            display = str(getattr(e, attr_d, '') or '')
            groups_raw = getattr(e, attr_g, None)
            member = []
            if groups_raw:
                member = list(groups_raw.values) if hasattr(groups_raw, 'values') else [str(groups_raw)]
            con.unbind()
        elif user_dn_tpl:
            user_dn = user_dn_tpl.replace('{username}', _ldap_escape(username))
            display, member = '', []
        else:
            return False, '', '', 'LDAP 未配置 bind_dn 或 user_dn_template'
        # 用用户自身 DN 校验密码
        con = Connection(server, user=user_dn, password=password, auto_bind=True,
                         receive_timeout=int(cfg.get('timeout', 8) or 8))
        if cfg.get('start_tls') and not cfg.get('use_ssl'):
            con.start_tls()
        authed = bool(con.bound)
        con.unbind()
        if not authed:
            return False, '', '', 'LDAP 凭据校验失败'
        role = _ldap_role(cfg, member)
        return True, role, display, 'LDAP 认证成功'
    except Exception as e:
        return False, '', '', 'LDAP 异常：%s' % type(e).__name__


def _ldap_escape(s):
    return str(s).replace('\\', '\\5c').replace('*', '\\2a').replace('(', '\\28').replace(')', '\\29').replace('\x00', '\\00')


def _ldap_role(cfg, member_of):
    mapping = cfg.get('group_role_map') or {}
    text = ' '.join(str(x) for x in (member_of or []))
    for group_dn, role in mapping.items():
        if group_dn and group_dn.lower() in text.lower():
            return role
    return cfg.get('default_role') or 'user'


def ldap_sync_user(username, role, display):
    """auto_create 时把 LDAP 用户落到 users.json（密码哈希为不可登录的随机串）"""
    try:
        users = C['_load_users']()
        hit = next((u for u in users if u['username'] == username), None)
        if hit:
            hit['role'] = role
            hit['source'] = 'ldap'
            hit['display'] = display or hit.get('display', '')
        else:
            users.append({'username': username,
                          'password_hash': C['generate_password_hash'](hashlib.sha256(os.urandom(32)).hexdigest()),
                          'role': role, 'source': 'ldap', 'display': display})
        C['_save_users'](users)
        return True
    except Exception:
        return False


def ldap_test(cfg, test_user='', test_pass=''):
    """配置页连通性/账号测试，不改动系统配置"""
    ok, ver = ldap_available()
    if not ok:
        return {'ok': False, 'error': '服务端未安装 ldap3（requirements 中应有 ldap3）'}
    if not cfg.get('host'):
        return {'ok': False, 'error': '未填写 LDAP 服务器地址'}
    old = _cfg()
    patched = _cfg()
    patched['ldap'] = _deep_merge_roles(patched.get('ldap', {}), cfg)
    # 临时写入以复用 ldap_authenticate
    C['save_config'](patched)
    try:
        try:
            from ldap3 import Server, Connection, ALL, Tls
            import ssl
            s = Server(cfg.get('host'), port=int(cfg.get('port', 389) or 389),
                       use_ssl=bool(cfg.get('use_ssl')),
                       tls=Tls(validate=ssl.CERT_NONE) if cfg.get('use_ssl') else None,
                       get_info=ALL, connect_timeout=6)
            bind = cfg.get('bind_dn') or ''
            con = Connection(s, user=bind or None, password=cfg.get('bind_password') or None,
                             auto_bind=bool(bind), receive_timeout=6)
            if not bind:
                con.open()
            server_ok = bool(con.bound or not bind)
            con.unbind()
            if not server_ok:
                return {'ok': False, 'error': '服务器可达，但绑定 DN/密码校验失败'}
        except Exception as e:
            return {'ok': False, 'error': '连接失败：%s: %s' % (type(e).__name__, str(e)[:160])}
        res = {'ok': True, 'ldap3': ver, 'server': cfg.get('host'), 'bind': '成功'}
        if test_user:
            ok2, role, disp, msg = ldap_authenticate(test_user, test_pass)
            res['user_check'] = {'ok': ok2, 'role': role, 'display': disp, 'message': msg}
        return res
    finally:
        C['save_config'](old)


# ============================================================
# 5. Syslog 集中日志
# ============================================================

FACILITY_NUM = {'kern': 0, 'user': 1, 'mail': 2, 'daemon': 3, 'auth': 4, 'syslog': 5,
                'local0': 16, 'local1': 17, 'local2': 18, 'local3': 19,
                'local4': 20, 'local5': 21, 'local6': 22, 'local7': 23}
LEVEL_NUM = {'debug': 7, 'info': 6, 'notice': 5, 'warning': 4,
             'error': 3, 'critical': 2, 'alert': 1, 'emergency': 0}


def _syslog_local_path():
    d = os.path.join(C['CONFIG_DIR'], 'logs')
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = C['CONFIG_DIR']
    return os.path.join(d, 'syslog.jsonl')


def syslog_emit(event, level='info', message='', fields=None, force=False):
    """发往远程 syslog，并可选本地集中存储。任何异常都不向上抛。

    force=True 供配置页「发送测试消息」使用：即使全局开关未启用，也写一条
    本地集中日志并返回可观测结果，便于验证链路而不改变配置。
    """
    cfg = _cfg().get('syslog', {})
    if not cfg.get('enabled') and not force:
        return {'sent': False, 'reason': 'disabled'}
    pri = FACILITY_NUM.get(cfg.get('facility', 'local0'), 16) * 8 + LEVEL_NUM.get(level, 6)
    host = socket.gethostname()
    tag = cfg.get('tag') or 'ncm'
    ts = datetime.now().strftime('%b %d %H:%M:%S')
    payload = dict(fields or {})
    payload.update({'event': event, 'level': level, 'message': message})
    structured = '-'  # RFC5424 结构化数据留空
    if (cfg.get('format') or 'rfc5424') == 'rfc3164':
        line = '<%d>%s %s %s[%d]: %s | %s' % (
            pri, ts.lstrip('0'), host, tag, os.getpid(), event, message)
    else:
        line = '<%d>1 %s %s %s %d %s %s %s' % (
            pri, datetime.now().astimezone().isoformat(timespec='seconds'),
            host, tag, os.getpid(), event, structured,
            message + (' ' + _jdump(payload) if cfg.get('include_fields') else ''))
    data = line.encode('utf-8', 'replace')
    sent, detail = False, ''
    proto = (cfg.get('protocol') or 'udp').lower()
    addr = cfg.get('host', '')
    port = int(cfg.get('port', 514) or 514)
    if addr:
        try:
            if proto == 'udp':
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(2)
                s.sendto(data, (addr, port))
                s.close()
            else:
                s = socket.create_connection((addr, port), timeout=3)
                if proto == 'tls':
                    import ssl
                    s = ssl.create_default_context().wrap_socket(s, server_hostname=addr)
                s.sendall(data + b'\n')
                s.close()
            sent, detail = True, '%s://%s:%d' % (proto, addr, port)
        except Exception as e:
            detail = '%s: %s' % (type(e).__name__, str(e)[:120])
    # 本地集中存储（带 5MB 简单轮转）
    if cfg.get('local_store', True):
        try:
            p = _syslog_local_path()
            if os.path.exists(p) and os.path.getsize(p) > 5 * 1024 * 1024:
                try:
                    os.replace(p, p + '.1')
                except Exception:
                    pass
            with open(p, 'a', encoding='utf-8') as f:
                rec = {'ts': _now(), 'priority': pri, 'event': event, 'level': level,
                       'message': message, 'remote': sent, 'remote_detail': detail}
                rec.update(payload)
                f.write(_jdump(rec) + '\n')
        except Exception:
            pass
    return {'sent': sent, 'detail': detail, 'line': line}


def on_event(action, target='', detail='', level='info'):
    """供主程序 audit() 调用的钩子：把操作审计同步到 syslog"""
    try:
        cfg = _cfg().get('syslog', {})
        events = cfg.get('events') or ['all']
        if events != ['all'] and 'all' not in events and action not in events:
            return
        if not cfg.get('include_audit', True) and action:
            return
        syslog_emit('ncm.audit.' + str(action), level,
                    '%s %s' % (action, target), {'target': str(target)[:200],
                                                 'detail': str(detail)[:300]})
    except Exception:
        pass


def syslog_stats(limit=20):
    p = _syslog_local_path()
    out = {'path': p, 'exists': os.path.isfile(p), 'size': 0, 'total': 0, 'rows': []}
    if not out['exists']:
        return out
    try:
        out['size'] = os.path.getsize(p)
        lines = []
        with open(p, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    lines.append(line)
        out['total'] = len(lines)
        for line in lines[-max(1, min(int(limit), 200)):]:
            try:
                out['rows'].append(json.loads(line))
            except Exception:
                pass
        out['rows'] = list(reversed(out['rows']))
    except Exception:
        pass
    return out


# ============================================================
# 6. 任意版本配置导出（编码 / 换行 / BOM）
# ============================================================

def _encode_text(text, encoding='utf-8', newline='LF', bom=False):
    enc = 'utf-8' if encoding == 'utf-8-bom' else encoding
    crlf = str(newline).upper() in ('CRLF', 'WINDOWS', 'DOS')
    t = text.replace('\r\n', '\n').replace('\r', '\n')
    if crlf:
        t = t.replace('\n', '\r\n')
    if encoding == 'utf-8-bom' or bom:
        return b'\xef\xbb\xbf' + t.encode(enc, 'replace')
    return t.encode(enc, 'replace')


def _config_text(name, ver):
    versions = C['git_versions'](name)
    if not versions:
        return None, None, '该设备还没有配置历史'
    sha = ver or versions[0]['sha']
    text = C['git_show'](sha, name)
    if not text:
        return None, None, '读取该版本配置失败'
    meta = next((v for v in versions if v['sha'] == sha), versions[0])
    return text, meta, ''


def _archive_text(name, filename):
    p = os.path.join(C['ARCHIVE_DIR'], name, filename)
    if not os.path.isfile(p):
        return None, '归档文件不存在'
    try:
        import gzip
        if filename.endswith('.gz'):
            with gzip.open(p, 'rb') as f:
                raw = f.read()
        else:
            with open(p, 'rb') as f:
                raw = f.read()
        for enc in ('utf-8', 'gb18030'):
            try:
                return raw.decode(enc), ''
            except UnicodeDecodeError:
                continue
        return raw.decode('utf-8', 'replace'), ''
    except Exception as e:
        return None, str(e)


# ============================================================
# 7. Zabbix 配置文件与模板下载
# ============================================================

ZABBIX_FILES = [
    {'key': 'ncm_backup.conf', 'label': 'Zabbix Agent UserParameter 配置',
     'note': '放到 /etc/zabbix/zabbix_agentd.d/，定义 ncm.* 监控键', 'path_key': 'monitor'},
    {'key': 'zabbix_ncm.py', 'label': '外部检查采集脚本',
     'note': '调用 NCM /api/monitor/* 取数，供 UserParameter 使用', 'path_key': 'monitor'},
    {'key': 'zabbix_setup.py', 'label': 'Zabbix 模板自动创建脚本',
     'note': '通过 Zabbix API 创建模板、监控项、触发器、LLD 并关联主机', 'path_key': 'monitor'},
    {'key': 'zabbix_template.json', 'label': 'Zabbix 监控模板（JSON）',
     'note': '可直接通过 Zabbix 前端 配置→模板→导入 导入', 'path_key': 'docs'},
    {'key': 'zabbix_guide.md', 'label': 'Zabbix 接入说明',
     'note': 'UserParameter、监控键、触发器与排错步骤', 'path_key': 'docs'},
]


def _zbx_path(item):
    base = C.get('MONITOR_DIR') if item['path_key'] == 'monitor' else C.get('DOCS_DIR')
    return os.path.join(base or C['CONFIG_DIR'], item['key'])


def zabbix_api(method, params, timeout=12):
    url = _cfg().get('zabbix', {}).get('api_url') or 'http://host.docker.internal/api_jsonrpc.php'
    d = {'jsonrpc': '2.0', 'method': method, 'params': params, 'id': 1}
    user = _cfg().get('zabbix', {}).get('api_user') or 'Admin'
    pw = _cfg().get('zabbix', {}).get('api_password') or 'zabbix'
    tok = None
    try:
        r = urllib.request.Request(url, data=_jdump({'jsonrpc': '2.0', 'method': 'user.login',
                                                     'params': {'username': user, 'password': pw},
                                                     'id': 1}).encode(),
                                   headers={'Content-Type': 'application/json-rpc'})
        tok = json.loads(urllib.request.urlopen(r, timeout=timeout).read().decode()).get('result')
    except Exception as e:
        return {'ok': False, 'error': 'Zabbix API 登录失败：%s' % type(e).__name__}
    h = {'Content-Type': 'application/json-rpc', 'Authorization': 'Bearer ' + str(tok)}
    try:
        r = urllib.request.Request(url, data=_jdump(d).encode(), headers=h)
        return {'ok': True, 'result': json.loads(urllib.request.urlopen(r, timeout=timeout).read().decode()).get('result')}
    except Exception as e:
        return {'ok': False, 'error': '%s 调用失败：%s' % (method, str(e)[:160])}


def zabbix_template_json():
    """优先用 API 导出真实模板，失败则回退到 docs 里的静态文件"""
    r = zabbix_api('template.get', {'output': ['templateid'],
                                   'filter': {'host': ['NCM-Backup-Monitor']}})
    tid = None
    if r.get('ok') and r.get('result'):
        tid = r['result'][0]['templateid']
    if tid:
        e = zabbix_api('configuration.export', {'format': 'json',
                                                'options': {'templates': [tid]}})
        if e.get('ok') and e.get('result'):
            return e['result'], 'Zabbix API 实时导出'
    p = os.path.join(C.get('DOCS_DIR') or C['CONFIG_DIR'], 'zabbix_template.json')
    if os.path.isfile(p):
        return open(p, 'r', encoding='utf-8').read(), '本地模板文件'
    return None, '模板不可用（Zabbix API 不可达且无本地文件）'


# ============================================================
# 8. 报表统计
# ============================================================

def _daterange(days):
    return (datetime.now() - timedelta(days=max(1, min(int(days), 3650)))).strftime('%Y-%m-%d')


def reports_summary(days=30):
    cut = _daterange(days)
    devices = C['read_devices']()
    status = C['fetch_oxidized_status']()
    groups = C['load_groups']()
    by_gid = {g['id']: g['name'] for g in groups}
    assigned = C['load_device_groups']()

    def dist(key):
        d = {}
        for x in devices:
            k = str(x.get(key) or '未设置')
            d[k] = d.get(k, 0) + 1
        return sorted([{'name': k, 'count': v} for k, v in d.items()], key=lambda x: -x['count'])

    st = {'ok': 0, 'bad': 0, 'unknown': 0}
    for d in devices:
        s = status.get(d['name'], {}).get('status', 'unknown')
        st[s if s in st else 'unknown'] += 1
    gdist = {}
    for d in devices:
        k = by_gid.get(assigned.get(d['name'], ''), '未分组')
        gdist[k] = gdist.get(k, 0) + 1

    # 归档
    arch_files, arch_bytes = 0, 0
    for p in glob.glob(os.path.join(C['ARCHIVE_DIR'], '*', '*')):
        if os.path.isfile(p):
            arch_files += 1
            arch_bytes += os.path.getsize(p)

    # SQLite 里的告警 / AI / 审计 / 指标
    alerts_by_event, alerts_by_day, ai_risk, audit_by_day, audit_users = {}, {}, {}, {}, {}
    notif_sent, notif_total = 0, 0
    try:
        con = _db()
        try:
            for r in con.execute("SELECT ts,event FROM alerts WHERE ts>=?", (cut,)):
                k = str(r[1]); alerts_by_event[k] = alerts_by_event.get(k, 0) + 1
                day = str(r[0])[:10]; alerts_by_day[day] = alerts_by_day.get(day, 0) + 1
            for r in con.execute("SELECT risk FROM ai_analysis WHERE ts>=?", (cut,)):
                k = str(r[0] or 'none'); ai_risk[k] = ai_risk.get(k, 0) + 1
            for r in con.execute("SELECT ts,operator FROM audit WHERE ts>=?", (cut,)):
                day = str(r[0])[:10]; audit_by_day[day] = audit_by_day.get(day, 0) + 1
                k = str(r[1] or '-'); audit_users[k] = audit_users.get(k, 0) + 1
            for r in con.execute("SELECT payload FROM alerts WHERE ts>=?", (cut,)):
                try:
                    d = json.loads(r[0] or '{}')
                    for ch in (d.get('channels') or []):
                        notif_total += 1
                        if ch.get('ok'):
                            notif_sent += 1
                except Exception:
                    pass
        finally:
            con.close()
    except Exception:
        pass

    # Git 配置变更趋势（按设备 log 的日期聚合）
    changes_by_day = {}
    versions_total = 0
    for d in devices[:400]:
        for v in C['git_versions'](d['name']):
            versions_total += 1
            day = str(v.get('time') or '')[:10]
            if day >= cut[:10]:
                changes_by_day[day] = changes_by_day.get(day, 0) + 1

    total = len(devices)
    success_rate = round(st['ok'] * 100.0 / total, 1) if total else 0.0
    score = max(0, min(100, int(success_rate * 0.6
                                + (100 if not alerts_by_event else max(0, 100 - sum(alerts_by_event.values()) * 2)) * 0.2
                                + (100 if arch_files else 40) * 0.2)))
    return {
        'ok': True, 'days': int(days), 'from': cut, 'generated': _now(),
        'overview': {'devices': total, 'success': st['ok'], 'failed': st['bad'],
                     'unknown': st['unknown'], 'success_rate': success_rate,
                     'groups': len(groups), 'versions': versions_total,
                     'archive_files': arch_files, 'archive_mb': round(arch_bytes / 1048576.0, 2),
                     'alerts': sum(alerts_by_event.values()), 'ai_reports': sum(ai_risk.values()),
                     'audits': sum(audit_by_day.values()), 'health_score': score},
        'dist': {'model': dist('model'), 'group': dist('group'),
                 'bgroup': sorted([{'name': k, 'count': v} for k, v in gdist.items()], key=lambda x: -x['count'])},
        'trend': {'alerts': [{'day': k, 'count': v} for k, v in sorted(alerts_by_day.items())],
                  'changes': [{'day': k, 'count': v} for k, v in sorted(changes_by_day.items())],
                  'audits': [{'day': k, 'count': v} for k, v in sorted(audit_by_day.items())]},
        'alerts_by_event': [{'name': k, 'count': v} for k, v in sorted(alerts_by_event.items(), key=lambda x: -x[1])],
        'ai_risk': [{'name': k, 'count': v} for k, v in sorted(ai_risk.items(), key=lambda x: -x[1])],
        'audit_users': [{'name': k, 'count': v} for k, v in sorted(audit_users.items(), key=lambda x: -x[1])[:10]],
        'notify': {'sent': notif_sent, 'total': notif_total,
                   'rate': round(notif_sent * 100.0 / notif_total, 1) if notif_total else 0.0},
        'devices_table': [{'name': d['name'], 'ip': d['ip'], 'model': d['model'],
                           'group': d['group'], 'bgroup': by_gid.get(assigned.get(d['name'], ''), '未分组'),
                           'status': status.get(d['name'], {}).get('status', 'unknown'),
                           'last': status.get(d['name'], {}).get('last', '')} for d in devices],
    }


def _csv_response(filename, header, rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(r)
    return _attachment(filename, b'\xef\xbb\xbf' + buf.getvalue().encode('utf-8'),
                       'text/csv; charset=utf-8')


# ============================================================
# 9. FTP 异地备份
# ============================================================

FTP_STATE_KEY = 'ftp_backup_state'


def _ftp_connect(cfg, timeout=10):
    host = cfg.get('host', '')
    port = int(cfg.get('port', 21) or 21)
    if cfg.get('tls'):
        f = ftplib.FTP_TLS()
        f.connect(host, port, timeout=timeout)
        f.auth()
        f.prot_p()
    else:
        f = ftplib.FTP()
        f.connect(host, port, timeout=timeout)
    f.login(cfg.get('username') or 'anonymous', cfg.get('password') or '')
    f.set_pasv(bool(cfg.get('passive', True)))
    return f


def _ftp_mkdirs(f, path):
    parts = [x for x in str(path or '').strip('/').split('/') if x]
    cur = ''
    for p in parts:
        cur += '/' + p
        try:
            f.mkd(cur)
        except Exception:
            pass


def ftp_backup(cfg=None, dry=False):
    cfg = cfg or _cfg().get('ftp', {})
    if not cfg.get('host'):
        return {'ok': False, 'error': '未配置 FTP 服务器'}
    started = time.time()
    files = []
    root = C['ARCHIVE_DIR']
    for p in sorted(glob.glob(os.path.join(root, '*', '*'))):
        if os.path.isfile(p) and not os.path.basename(p).startswith('.'):
            files.append(p)
    db_files = []
    if cfg.get('backup_db', True):
        try:
            snap = os.path.join(tempfile.gettempdir(), 'ncm_ftp_%s.db' % datetime.now().strftime('%H%M%S'))
            src = sqlite3.connect(os.path.join(C['CONFIG_DIR'], 'ncm.db'), timeout=15)
            dst = sqlite3.connect(snap)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            db_files.append((snap, '_database/ncm.db'))
        except Exception as e:
            result_db_err = str(e)[:120]
    result = {'ok': True, 'dry': dry, 'total': len(files), 'db_files': [x[1] for x in db_files],
              'uploaded': 0, 'skipped': 0,
              'failed': 0, 'bytes': 0, 'errors': [], 'started': _now(),
              'server': ('%s:%s/%s' % (cfg.get('host'), cfg.get('port', 21),
                                       str(cfg.get('remote_dir') or '').strip('/'))).rstrip('/'),
              'duration': 0}
    if dry:
        result['sample'] = [os.path.relpath(p, root) for p in files[:20]] + [x[1] for x in db_files]
        result['total'] += len(db_files)
        return result
    if not files and not db_files:
        result['error'] = '归档目录为空且没有数据库快照，没有可上传的文件'
        return result
    try:
        f = _ftp_connect(cfg, int(cfg.get('timeout', 10) or 10))
        base = str(cfg.get('remote_dir') or 'ncm-backup').strip('/')
        _ftp_mkdirs(f, base)
        # 记录已存在的远端文件，避免重复上传
        todo = [(p, os.path.relpath(p, root).replace('\\', '/')) for p in files] + db_files
        for p, rel in todo:
            parts = rel.split('/')
            rdir = base + '/' + '/'.join(_safe_name(x) for x in parts[:-1])
            _ftp_mkdirs(f, rdir)
            try:
                f.cwd('/')
                remote = rdir + '/' + parts[-1]
                size = os.path.getsize(p)
                exists = False
                if cfg.get('skip_existing', True) and not rel.startswith('_database/'):
                    try:
                        f.voidcmd('TYPE I')
                        exists = f.size(remote) == size
                    except Exception:
                        exists = False
                if exists:
                    result['skipped'] += 1
                    continue
                with open(p, 'rb') as fp:
                    f.storbinary('STOR ' + remote, fp)
                result['uploaded'] += 1
                result['bytes'] += size
            except Exception as e:
                result['failed'] += 1
                if len(result['errors']) < 10:
                    result['errors'].append('%s: %s' % (os.path.basename(p), str(e)[:100]))
        for p, _ in db_files:
            try:
                os.remove(p)
            except Exception:
                pass
        try:
            f.quit()
        except Exception:
            pass
    except Exception as e:
        result['ok'] = False
        result['error'] = '%s: %s' % (type(e).__name__, str(e)[:200])
    result['duration'] = round(time.time() - started, 2)
    result['finished'] = _now()
    state = dict(result)
    _kv_set(FTP_STATE_KEY, state)
    C['audit']('ftp_backup', str(cfg.get('host')),
               {'uploaded': result['uploaded'], 'failed': result['failed']},
               'ok' if result['ok'] and not result['failed'] else 'warn')
    return result


def ftp_test(cfg):
    if not cfg.get('host'):
        return {'ok': False, 'error': '未填写 FTP 服务器地址'}
    try:
        f = _ftp_connect(cfg, 8)
        pwd = f.pwd()
        try:
            f.cwd(str(cfg.get('remote_dir') or '/').strip('/') or '/')
            cwd = f.pwd()
        except Exception as e:
            cwd = '目录不可进入（%s），上传时会自动创建' % str(e)[:80]
        f.quit()
        return {'ok': True, 'root': pwd, 'remote_dir': cwd,
                'tls': bool(cfg.get('tls')), 'passive': bool(cfg.get('passive', True))}
    except Exception as e:
        return {'ok': False, 'error': '%s: %s' % (type(e).__name__, str(e)[:200])}


def _ftp_loop():
    while True:
        time.sleep(60)
        try:
            cfg = _cfg().get('ftp', {})
            if not cfg.get('enabled') or not cfg.get('host'):
                continue
            interval = max(300, int(cfg.get('interval', 3600) or 3600))
            st = _kv_get(FTP_STATE_KEY, {}) or {}
            last = st.get('finished') or ''
            if last:
                t = datetime.strptime(last, '%Y-%m-%d %H:%M:%S')
                if (datetime.now() - t).total_seconds() < interval:
                    continue
            ftp_backup(cfg)
        except Exception:
            pass


# ============================================================
# 10. 目录规划
# ============================================================

LAYOUT_DOC = [
    {'path': 'app/', 'label': '应用代码', 'items': 'app.py / ncm_ext.py / ncm_ext2.py / templates/ / Dockerfile / docker-compose.yml / requirements.txt / .gitconfig-root'},
    {'path': 'config/', 'label': 'Oxidized 与系统配置', 'items': 'config / router.db / users.json / groups.json / device_groups.json / system_config.json / roles.json / configs.git/ / logs/'},
    {'path': 'data/', 'label': '运行数据（可备份）', 'items': 'archive/（配置归档）/ ncm.db / audit.jsonl / syslog.jsonl / exports/ / reports/'},
    {'path': 'scripts/', 'label': '钩子与运维脚本', 'items': 'rotate_last5.rb / backup-oxidized.sh'},
    {'path': 'monitor/', 'label': 'Zabbix 监控', 'items': 'zabbix_ncm.py / zabbix_setup.py / ncm_backup.conf'},
    {'path': 'docs/', 'label': '文档与模板', 'items': 'DEPLOY.md / zabbix_template.json / zabbix_guide.md / 目录规范.md'},
    {'path': 'backup/', 'label': '本地备份输出', 'items': '按日期打包的 config + data 快照'},
]


def layout_info():
    """目录规范说明。这些是宿主机路径，容器内不可见（只挂载了 data/config），
    因此不做存在性判断，避免把「容器内看不到」误报成「目录不存在」。"""
    root = C.get('NCM_ROOT') or '/opt/oxidized-backup'
    dirs = [dict(d, absolute=os.path.join(root, d['path'].rstrip('/')),
                 scope='host', items_note='宿主机目录，容器内不可见')
            for d in LAYOUT_DOC]
    compat = [{'legacy': k, 'target': '/opt/oxidized-backup/' + v, 'scope': 'host'}
              for k, v in (('oxidized-manager', 'app'), ('oxidized-config', 'config'),
                           ('config-archive', 'data/archive'),
                           ('oxidized-scripts', 'scripts'), ('ncm-monitor', 'monitor'))]
    return {'ok': True, 'root': root, 'dirs': dirs, 'compat': compat,
            'config_dir': C['CONFIG_DIR'], 'archive_dir': C['ARCHIVE_DIR'],
            'mounts': {'/data/oxidized-config': C['CONFIG_DIR'],
                       '/data/config-archive': C['ARCHIVE_DIR']},
            'note': '宿主机统一根 /opt/oxidized-backup；旧路径为兼容软链；容器内只挂载 config 与 archive'}


# ============================================================
# 路由注册
# ============================================================

def init(app, ctx):
    global C, _started
    C = ctx
    auth = lambda f: C['require_auth'](f)
    admin = lambda f: C['require_admin'](f)

    def perm(p):
        def deco(f):
            @wraps(f)
            @auth
            def w(*a, **k):
                u = C['current_user']() or {}
                own = u.get('permissions') or []
                if isinstance(own, str):
                    try:
                        own = json.loads(own)
                    except Exception:
                        own = []
                if u.get('role') == 'admin' or p in permissions_of(u.get('role', '')) or p in own:
                    return f(*a, **k)
                return jsonify({'ok': False, 'error': '缺少权限：' + p}), 403
            return w
        return deco

    # ---- 1. 清单导入 ----
    @app.route('/api/import/parse', methods=['POST'])
    @perm('device_edit')
    def _x_import_parse():
        d = request.get_json(silent=True) or {}
        try:
            rows, cols, meta = _parse_table(d.get('filename', ''), d.get('content', ''))
        except Exception as e:
            return jsonify({'ok': False, 'error': '解析失败：%s' % str(e)[:200]}), 400
        checked = check_rows(rows, probe=bool(d.get('probe')),
                             probe_port=int(d.get('probe_port') or 22))
        C['audit']('import_parse', d.get('filename', ''),
                   {'rows': len(rows), 'encoding': meta.get('encoding'), 'sheet': meta.get('sheet')})
        return jsonify({'ok': True, 'rows': checked, 'columns': cols, 'meta': meta,
                        'models': C.get('MODELS', []), 'groups': C.get('GROUPS', []),
                        'account_groups': sorted(_account_groups()),
                        'oxidized_online': _oxidized_reachable(),
                        'options': {'models': C.get('MODELS', []), 'groups': C.get('GROUPS', []),
                                    'gid_options': [{'id': g['id'], 'name': g['name']} for g in C['load_groups']()]}})

    @app.route('/api/import/check', methods=['POST'])
    @perm('device_edit')
    def _x_import_check():
        d = request.get_json(silent=True) or {}
        rows = d.get('rows') or []
        if len(rows) > 2000:
            return jsonify({'ok': False, 'error': '单批次最多 2000 行'}), 400
        return jsonify({'ok': True, 'rows': check_rows(rows, probe=bool(d.get('probe')),
                                                      probe_port=int(d.get('probe_port') or 22)),
                        'oxidized_online': _oxidized_reachable()})

    @app.route('/api/import/commit', methods=['POST'])
    @perm('device_edit')
    def _x_import_commit():
        d = request.get_json(silent=True) or {}
        rows = [r for r in (d.get('rows') or []) if r.get('checked')]
        if not rows:
            return jsonify({'ok': False, 'error': '没有勾选任何主机'}), 400
        if len(rows) > 2000:
            return jsonify({'ok': False, 'error': '单批次最多 2000 行'}), 400
        gid = str(d.get('gid') or '').strip()
        results, added, reloaded = _commit_rows(rows, gid, d.get('dedup') or 'skip')
        C['audit']('import_commit', '批量导入',
                   {'selected': len(rows), 'added': len(added), 'reloaded': reloaded})
        return jsonify({'ok': True, 'results': results, 'added': added, 'reloaded': reloaded,
                        'summary': {'total': len(rows),
                                    'added': sum(1 for x in results if x['status'] == 'added'),
                                    'updated': sum(1 for x in results if x['status'] == 'updated'),
                                    'failed': sum(1 for x in results if x['status'] == 'failed')}})

    @app.route('/api/import/template')
    @auth
    def _x_import_template():
        head = '设备名,管理IP,模型,账号组,分组路径,备注\n'
        sample = ('HQ-C-SW-001,192.168.30.101,comware,switch,总公司/IT部/接入层,示例设备\n'
                  'HQ-C-SW-002,192.168.30.102,comware,switch,总公司/IT部/接入层,\n')
        return _attachment('NCM设备导入模板.csv', b'\xef\xbb\xbf' + (head + sample).encode('utf-8'),
                           'text/csv; charset=utf-8')

    # ---- 2. 批量操作 / 克隆 ----
    @app.route('/api/devices/batch', methods=['POST'])
    @perm('device_edit')
    def _x_devices_batch():
        d = request.get_json(silent=True) or {}
        names = list(d.get('names') or [])
        if not names:
            return jsonify({'ok': False, 'error': '未选择设备'}), 400
        out, err = _batch_devices(names, d.get('action') or '', str(d.get('value') or ''))
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        C['audit']('device_batch', d.get('action') or '',
                   {'count': len(names), 'value': str(d.get('value') or '')[:100]})
        return jsonify(dict(out, ok=True))

    @app.route('/api/devices/clone', methods=['POST'])
    @perm('device_edit')
    def _x_devices_clone():
        d = request.get_json(silent=True) or {}
        out, err = _clone_rows(d.get('source', ''), d.get('count', 1), d.get('pattern', ''),
                               d.get('ip_start', ''), d.get('step', 1), d.get('gid', ''),
                               dry_run=bool(d.get('dry_run')))
        if err:
            return jsonify({'ok': False, 'error': err}), 400
        if not d.get('dry_run'):
            C['audit']('device_clone', d.get('source', ''),
                       {'count': d.get('count'), 'pattern': d.get('pattern')})
        return jsonify(dict(out, ok=True))

    @app.route('/api/devices/export')
    @perm('device_view')
    def _x_devices_export():
        devices = C['read_devices']()
        return _csv_response('NCM设备清单.csv',
                             ['设备名', '管理IP', '模型', '账号组', '设备组'],
                             [[d['name'], d['ip'], d['model'], d['group'], ''] for d in devices])

    # ---- 4. 角色 / LDAP ----
    @app.route('/api/system/roles')
    @auth
    def _x_roles_get():
        return jsonify({'ok': True, 'roles': load_roles(), 'permissions': PERMISSIONS,
                        'role_names': list(load_roles().keys())})

    @app.route('/api/system/roles', methods=['PUT'])
    @admin
    def _x_roles_put():
        d = request.get_json(silent=True) or {}
        roles = d.get('roles') if isinstance(d.get('roles'), dict) else None
        if not roles:
            return jsonify({'ok': False, 'error': '缺少 roles'}), 400
        valid = {p[0] for p in PERMISSIONS}
        cur = load_roles()
        for k, v in list(roles.items()):
            if not re.match(r'^[A-Za-z0-9_-]{1,24}$', str(k)):
                return jsonify({'ok': False, 'error': '角色标识不合法：' + str(k)}), 400
            if not isinstance(v, dict):
                return jsonify({'ok': False, 'error': '角色定义不合法'}), 400
            v['permissions'] = [x for x in (v.get('permissions') or []) if x in valid]
            if cur.get(k, {}).get('builtin'):
                v['builtin'] = True
        new = _deep_merge_roles(cur, roles)
        new['admin']['permissions'] = [p[0] for p in PERMISSIONS]
        save_roles(new)
        C['audit']('roles_update', 'roles.json', {'roles': list(roles.keys())})
        return jsonify({'ok': True, 'roles': new})

    @app.route('/api/system/roles', methods=['DELETE'])
    @admin
    def _x_roles_delete():
        name = (request.get_json(silent=True) or {}).get('name', '')
        cur = load_roles()
        if cur.get(name, {}).get('builtin'):
            return jsonify({'ok': False, 'error': '内置角色不可删除'}), 400
        if name not in cur:
            return jsonify({'ok': False, 'error': '角色不存在'}), 404
        if any(u.get('role') == name for u in C['_load_users']()):
            return jsonify({'ok': False, 'error': '仍有账号使用该角色，请先调整账号角色'}), 400
        del cur[name]
        save_roles(cur)
        C['audit']('roles_delete', name)
        return jsonify({'ok': True, 'roles': cur})

    @app.route('/api/system/ldap/test', methods=['POST'])
    @admin
    def _x_ldap_test():
        d = request.get_json(silent=True) or {}
        old = _cfg()
        patch = d.get('ldap') or {}
        # 恢复 *** 占位：密钥类字段保留原值
        for k in ('bind_password',):
            if patch.get(k) == '***':
                patch[k] = old.get('ldap', {}).get(k, '')
        return jsonify(ldap_test(_deep_merge_roles(old.get('ldap', {}), patch),
                                 d.get('test_user', ''), d.get('test_pass', '')))

    @app.route('/api/system/ldap/status')
    @auth
    def _x_ldap_status():
        ok, ver = ldap_available()
        cfg = _cfg().get('ldap', {})
        return jsonify({'ok': True, 'available': ok, 'ldap3': ver,
                        'enabled': bool(cfg.get('enabled')),
                        'host': cfg.get('host', ''), 'port': cfg.get('port', 389),
                        'default_role': cfg.get('default_role', 'user'),
                        'auto_create': bool(cfg.get('auto_create')),
                        'ldap_users': sum(1 for u in C['_load_users']() if u.get('source') == 'ldap')})

    # ---- 5. Syslog ----
    @app.route('/api/system/syslog/test', methods=['POST'])
    @admin
    def _x_syslog_test():
        d = request.get_json(silent=True) or {}
        cfg = _cfg()
        if d.get('syslog'):
            cfg['syslog'] = _deep_merge_roles(cfg.get('syslog', {}), d['syslog'])
            C['save_config'](cfg)
        r = syslog_emit('ncm.test', 'info', 'NCM Syslog 连通性测试消息',
                        {'operator': (C['current_user']() or {}).get('username', '')}, force=True)
        r['note'] = '测试消息始终写入本地集中日志；只有启用 Syslog 且填写远端地址时才外发'
        return jsonify({'ok': True, 'result': r, 'stats': syslog_stats(5)})

    @app.route('/api/system/syslog/stats')
    @auth
    def _x_syslog_stats():
        return jsonify(dict(syslog_stats(int(request.args.get('limit', 20))), ok=True,
                            config=_cfg().get('syslog', {})))

    # ---- 6. 配置导出 ----
    @app.route('/api/export/encodings')
    @auth
    def _x_encodings():
        return jsonify({'ok': True, 'encodings': EXPORT_ENCODINGS,
                        'newlines': [{'id': 'LF', 'label': 'LF（Unix/Linux）'},
                                     {'id': 'CRLF', 'label': 'CRLF（Windows）'}]})

    @app.route('/api/config/<name>/export')
    @perm('config_export')
    def _x_config_export(name):
        text, meta, err = _config_text(name, request.args.get('ver', ''))
        if err:
            return jsonify({'ok': False, 'error': err}), 404
        enc = request.args.get('encoding', 'utf-8')
        if enc not in [x['id'] for x in EXPORT_ENCODINGS]:
            enc = 'utf-8'
        nl = request.args.get('newline', 'LF')
        body = _encode_text(text, enc, nl)
        stamp = str((meta or {}).get('time') or '')[:10].replace(':', '-')
        fn = '%s_%s_%s.txt' % (_safe_name(name), (meta or {}).get('sha', '')[:8], stamp)
        C['audit']('config_export', name, {'ver': (meta or {}).get('sha', '')[:8], 'encoding': enc})
        return _attachment(fn, body, 'text/plain; charset=' + ('utf-8' if enc.startswith('utf-8') else enc))

    @app.route('/api/archive/<name>/export')
    @perm('config_export')
    def _x_archive_export(name):
        fn = request.args.get('file', '')
        text, err = _archive_text(name, fn)
        if err:
            return jsonify({'ok': False, 'error': err}), 404
        enc = request.args.get('encoding', 'utf-8')
        if enc not in [x['id'] for x in EXPORT_ENCODINGS]:
            enc = 'utf-8'
        body = _encode_text(text, enc, request.args.get('newline', 'LF'))
        C['audit']('archive_export', name, {'file': fn, 'encoding': enc})
        return _attachment('%s_%s' % (_safe_name(name), _safe_name(fn).replace('.gz', '.txt')),
                           body, 'text/plain; charset=' + ('utf-8' if enc.startswith('utf-8') else enc))

    @app.route('/api/export/batch', methods=['POST'])
    @perm('config_export')
    def _x_export_batch():
        d = request.get_json(silent=True) or {}
        names = list(d.get('names') or [])
        if not names:
            return jsonify({'ok': False, 'error': '未选择设备'}), 400
        enc = d.get('encoding', 'utf-8')
        if enc not in [x['id'] for x in EXPORT_ENCODINGS]:
            enc = 'utf-8'
        nl = d.get('newline', 'LF')
        buf = io.BytesIO()
        ok_count = 0
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            for n in names[:300]:
                text, meta, err = _config_text(n, d.get('ver') or '')
                if err:
                    z.writestr('README.txt', '%s: %s\n' % (n, err))
                    continue
                z.writestr(_safe_name(n) + '_' + (meta or {}).get('sha', '')[:8] + '.txt',
                           _encode_text(text, enc, nl))
                ok_count += 1
            z.writestr('导出说明.txt', ('NCM 配置批量导出\n时间：%s\n编码：%s\n换行：%s\n设备数：%d\n'
                                    % (_now(), enc, nl, ok_count)).encode('utf-8'))
        C['audit']('config_export_batch', 'ZIP', {'devices': ok_count, 'encoding': enc})
        return _attachment('NCM配置批量导出_%s.zip' % datetime.now().strftime('%Y%m%d_%H%M%S'),
                           buf.getvalue(), 'application/zip')

    # ---- 7. Zabbix 配置下载 ----
    @app.route('/api/zabbix/files')
    @auth
    def _x_zbx_files():
        out = []
        for it in ZABBIX_FILES:
            p = _zbx_path(it)
            d = dict(it)
            d.update({'exists': os.path.isfile(p), 'size': os.path.getsize(p) if os.path.isfile(p) else 0,
                      'path': p})
            out.append(d)
        return jsonify({'ok': True, 'files': out, 'layout': (C.get('MONITOR_DIR') or '')})

    @app.route('/api/zabbix/download/<key>')
    @auth
    def _x_zbx_download(key):
        it = next((x for x in ZABBIX_FILES if x['key'] == key), None)
        if not it:
            return jsonify({'ok': False, 'error': '文件不存在'}), 404
        if key == 'zabbix_template.json':
            txt, src = zabbix_template_json()
            if txt is None:
                return jsonify({'ok': False, 'error': src}), 404
            body = txt.encode('utf-8') if isinstance(txt, str) else _jdump(txt).encode('utf-8')
            # Zabbix 导入要求合法 JSON；API 导出结果是字符串
            try:
                json.loads(body.decode('utf-8'))
            except Exception:
                body = json.dumps({'zabbix_export': json.loads(body)}, ensure_ascii=False, indent=2).encode('utf-8')
            C['audit']('zabbix_template_download', key, {'source': src})
            return _attachment('zabbix_template.json', body, 'application/json; charset=utf-8')
        p = _zbx_path(it)
        if not os.path.isfile(p):
            return jsonify({'ok': False, 'error': '文件不存在：' + p}), 404
        C['audit']('zabbix_config_download', key)
        return _attachment(key, open(p, 'rb').read(),
                           'text/plain; charset=utf-8' if key.endswith(('.conf', '.py', '.md')) else 'application/octet-stream')

    @app.route('/api/zabbix/status')
    @auth
    def _x_zbx_status():
        r = zabbix_api('apiinfo.version', {})
        res = {'ok': r.get('ok'), 'version': r.get('result') if r.get('ok') else None,
               'error': r.get('error'), 'template': None, 'items': 0, 'host_linked': False}
        if r.get('ok'):
            t = zabbix_api('template.get', {'output': ['templateid', 'host'],
                                           'filter': {'host': ['NCM-Backup-Monitor']}})
            if t.get('ok') and t.get('result'):
                tid = t['result'][0]['templateid']
                res['template'] = t['result'][0]['host']
                it = zabbix_api('item.get', {'output': ['itemid'], 'templateids': tid, 'countOutput': True})
                res['items'] = it.get('result', 0) if it.get('ok') else 0
                h = zabbix_api('host.get', {'output': ['hostid'], 'templateids': tid})
                res['host_linked'] = bool(h.get('ok') and h.get('result'))
        return jsonify(res)

    # ---- 8. 报表统计 ----
    @app.route('/api/reports/summary')
    @perm('monitor_view')
    def _x_reports():
        return jsonify(reports_summary(request.args.get('days', 30)))

    @app.route('/api/reports/export')
    @perm('monitor_view')
    def _x_reports_export():
        days = request.args.get('days', 30)
        typ = request.args.get('type', 'summary')
        s = reports_summary(days)
        if typ == 'devices':
            return _csv_response('NCM设备状态报表.csv',
                                 ['设备名', '管理IP', '模型', '账号组', '设备组', '采集状态', '最近采集'],
                                 [[x['name'], x['ip'], x['model'], x['group'], x['bgroup'], x['status'], x['last']]
                                  for x in s['devices_table']])
        if typ == 'changes':
            return _csv_response('NCM变更趋势报表.csv', ['日期', '配置变更次数', '告警数', '审计操作数'],
                                 [[x['day'], x['count'], 0, 0] for x in s['trend']['changes']])
        o = s['overview']
        rows = [[k, v] for k, v in o.items()]
        rows += [['按模型-' + x['name'], x['count']] for x in s['dist']['model']]
        rows += [['按账号组-' + x['name'], x['count']] for x in s['dist']['group']]
        rows += [['告警-' + x['name'], x['count']] for x in s['alerts_by_event']]
        C['audit']('report_export', typ, {'days': days})
        return _csv_response('NCM统计报表_%s.csv' % datetime.now().strftime('%Y%m%d'), ['指标', '数值'], rows)

    # ---- 9. FTP 异地备份 ----
    @app.route('/api/system/ftp/test', methods=['POST'])
    @admin
    def _x_ftp_test():
        d = request.get_json(silent=True) or {}
        old = _cfg().get('ftp', {})
        cfg = _deep_merge_roles(old, d.get('ftp') or {})
        for k in ('password',):
            if cfg.get(k) == '***':
                cfg[k] = old.get(k, '')
        return jsonify(ftp_test(cfg))

    @app.route('/api/system/ftp/run', methods=['POST'])
    @admin
    def _x_ftp_run():
        d = request.get_json(silent=True) or {}
        old = _cfg().get('ftp', {})
        cfg = _deep_merge_roles(old, d.get('ftp') or {})
        for k in ('password',):
            if cfg.get(k) == '***':
                cfg[k] = old.get(k, '')
        return jsonify(ftp_backup(cfg, dry=bool(d.get('dry'))))

    @app.route('/api/system/ftp/status')
    @auth
    def _x_ftp_status():
        cfg = _cfg().get('ftp', {})
        st = _kv_get(FTP_STATE_KEY, {}) or {}
        return jsonify({'ok': True, 'state': st,
                        'config': {k: ('***' if k == 'password' and v else v) for k, v in cfg.items()}})

    # ---- 10. 目录规划 ----
    @app.route('/api/system/layout')
    @auth
    def _x_layout():
        return jsonify(layout_info())

    # 后台 FTP 定时线程
    if not _started:
        _started = True
        threading.Thread(target=_ftp_loop, daemon=True, name='ncm-ftp-backup').start()
        print('[ncm_ext2] 扩展模块 v2 已加载，路由已注册')

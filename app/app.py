#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Oxidized 设备管理页面
职责：只做设备清单(router.db)的增删改查 + 触发 Oxidized 重载 + 展示 Git 配置历史
不采集配置、不登录设备 —— 这些仍然由 Oxidized 本体完成
"""
import os
import re
import io
import json
import glob
import time
import uuid
import difflib
import subprocess
import threading
from datetime import datetime
from functools import wraps
from flask import Flask, request, jsonify, Response, render_template, session, redirect
from werkzeug.security import generate_password_hash, check_password_hash

# 扩展模块（系统配置 / SQLite / 通知 / 监控 / AI / Zabbix），缺失时主程序仍可独立运行
try:
    import ncm_ext
except Exception as _ext_err:
    ncm_ext = None
    print('[warn] ncm_ext 未加载:', _ext_err)

# v1.1.0 扩展：清单导入 / 批量与克隆 / 角色与 LDAP / Syslog / 导出 / Zabbix / 报表 / FTP
try:
    import ncm_ext2
except Exception as _ext2_err:
    ncm_ext2 = None
    print('[warn] ncm_ext2 未加载:', _ext2_err)

# v1.2.0 扩展：统一 SQLite 存储 / LDAP 用户导入 / Zabbix 数据面 / AI 模型 / 备份恢复 / 主机克隆
try:
    import ncm_ext3
except Exception as _ext3_err:
    ncm_ext3 = None
    print('[warn] ncm_ext3 未加载:', _ext3_err)

app = Flask(__name__)
VERSION = os.environ.get('MANAGER_VERSION', '1.2.1')
app.secret_key = os.environ.get('MANAGER_SECRET', 'change-me-oxidized-manager')

# ---------- 路径配置（与 docker-compose 的挂载保持一致）----------
CONFIG_DIR = os.environ.get('OX_CONFIG_DIR', '/data/oxidized-config')
ROUTER_DB = os.path.join(CONFIG_DIR, 'router.db')
GIT_REPO = os.path.join(CONFIG_DIR, 'configs.git')
ARCHIVE_DIR = os.environ.get('OX_ARCHIVE_DIR', '/data/config-archive')
OXIDIZED_URL = os.environ.get('OXIDIZED_URL', 'http://oxidized:8888')
RELOAD_URL = OXIDIZED_URL + '/reload'
NODES_URL = OXIDIZED_URL + '/nodes.json'

# 设备名 / IP 校验规则。设备名不允许冒号，因为 router.db 用冒号做分隔符
# 设备名会被用作 Git 文件名和 URL 片段：允许 # @ + ( ) 这些设备 sysname 里常见的字符，
# 但禁止 冒号 / 斜杠 / 引号 / 空格，它们分别会破坏 router.db、路径和页面上传参
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._@#+()-]{0,63}$')
IP_RE = re.compile(r'^(\d{1,3}\.){3}\d{1,3}$')
MODELS = ['fortigate', 'comware', 'vrp', 'huawei', 'h3c']
GROUPS = ['firewall', 'switch', 'wireless', 'default']

# 写文件要串行，避免并发把清单写坏
lock = threading.Lock()

# ---------- 操作审计（借鉴 NCM 规格书 §8.7 / §13：只记状态与非敏感信息）----------
AUDIT_FILE = os.path.join(CONFIG_DIR, 'audit.jsonl')
AUDIT_LIMIT = 3000
_SENSITIVE = ('password', 'passwd', 'pass', 'secret', 'private_key', 'credential', 'token')


def _audit_clean(obj, depth=0):
    """把任意结构里的敏感字段替换成 ***；递归深度和字符串长度都设上限"""
    if depth > 4:
        return '...'
    if isinstance(obj, dict):
        return {str(k): ('***' if any(x in str(k).lower() for x in _SENSITIVE)
                         else _audit_clean(v, depth + 1)) for k, v in list(obj.items())[:30]}
    if isinstance(obj, (list, tuple)):
        return [_audit_clean(x, depth + 1) for x in list(obj)[:30]]
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    return str(obj)[:300]


def audit(action, target='', detail=None, result='ok'):
    """追加一条审计事件。详情强制脱敏，绝不记录明文密码 / 私钥 / 会话内容。

    审计写失败不能影响业务，所以异常一律吞掉。
    """
    try:
        u = current_user() or {}
        rec = {
            'ts': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'operator': u.get('username', '-'),
            'role': u.get('role', '-'),
            'src_ip': (request.headers.get('X-Forwarded-For') or request.remote_addr or '-').split(',')[0].strip(),
            'action': str(action),
            'target': str(target)[:120],
            'result': str(result),
            'detail': _audit_clean(detail) if detail is not None else '',
        }
        if ncm_ext is not None:
            # SQLite 追加写 + 索引，避免 JSONL 随数据量线性变慢；失败时内部自动回退 JSONL
            ncm_ext.audit_write(rec)
        else:
            with lock:
                with open(AUDIT_FILE, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        if ncm_ext2 is not None:
            ncm_ext2.on_event(str(action), rec['target'],
                              json.dumps(rec['detail'], ensure_ascii=False)[:300],
                              'info' if result == 'ok' else 'warning')
    except Exception:
        pass


def load_audit(limit=200, action='', q=''):
    """倒序读取审计记录，支持按动作和关键字过滤（优先走 SQLite 索引查询）"""
    if ncm_ext is not None:
        return ncm_ext.audit_query(limit, action, q)
    rows = []
    try:
        with open(AUDIT_FILE, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if action and r.get('action') != action:
                    continue
                if q and q.lower() not in json.dumps(r, ensure_ascii=False).lower():
                    continue
                rows.append(r)
    except Exception:
        return []
    return list(reversed(rows[-max(1, min(int(limit), AUDIT_LIMIT)):]))

# ---------- 多账号 + 角色鉴权：账号存 users.json，密码只存哈希 ----------
USERS_FILE = os.path.join(CONFIG_DIR, 'users.json')
USER_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{2,31}$')
def all_roles():
    """角色来自 SQLite 中的 roles.json 文档（角色配置页可增删）"""
    try:
        if ncm_ext2 is not None:
            r = ncm_ext2.load_roles()
            if r:
                return tuple(r.keys())
    except Exception:
        pass
    return ('admin', 'operator', 'user', 'auditor')


ROLES = ('admin', 'user')  # 兼容旧校验，实际校验用 all_roles()


def _init_users():
    """首次启动：账号主存 SQLite users 表（ncm_ext3 自动迁移 users.json）。
    DB 为空时才用 compose 里的 MANAGER_USER/MANAGER_PASS 建初始管理员。"""
    if ncm_ext3 is not None:
        try:
            if ncm_ext3.load_users():
                return
        except Exception as e:
            print('[warn] users 表读取失败:', e)
    boot = [{
        'username': os.environ.get('MANAGER_USER', 'admin'),
        'password_hash': generate_password_hash(os.environ.get('MANAGER_PASS', 'admin123')),
        'role': 'admin', 'source': 'local', 'display': '',
    }]
    _save_users(boot)


def _load_users():
    """用户主存 SQLite；users.json 仅作冷备镜像"""
    if ncm_ext3 is not None:
        try:
            return ncm_ext3.load_users()
        except Exception:
            pass
    try:
        with open(USERS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def _save_users(users):
    """写 SQLite 主存储，并同步刷新 users.json 冷备镜像（600）"""
    if ncm_ext3 is not None:
        try:
            return ncm_ext3.save_users(users)
        except Exception:
            pass
    tmp = USERS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(users, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, USERS_FILE)


_init_users()

# 登录失败限速：同一账号 5 分钟内错 5 次锁 60 秒，防暴力破解
_failed = {}


def _login_locked(u):
    cnt, until = _failed.get(u, (0, 0))
    return cnt >= 5 and time.time() < until


def _note_failed(u):
    cnt, until = _failed.get(u, (0, 0))
    if time.time() >= until:
        cnt = 0
    cnt += 1
    _failed[u] = (cnt, time.time() + 60 if cnt >= 5 else until)


def current_user():
    name = session.get('user')
    if not name:
        return None
    return next((u for u in _load_users() if u['username'] == name), None)


def require_auth(fn):
    """检查是否登录；API 返回 401 JSON，页面返回跳转登录页"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        u = current_user()
        if not u or u.get('enabled', 1) == 0 or u.get('enabled') is False:
            if request.path.startswith('/api/'):
                return jsonify({'ok': False, 'error': '未登录或登录已过期', 'login_required': True}), 401
            return redirect('/login')
        return fn(*args, **kwargs)
    return wrapper


def require_admin(fn):
    """在 require_auth 基础上再要求 admin 角色"""
    @wraps(fn)
    @require_auth
    def wrapper(*args, **kwargs):
        if current_user()['role'] != 'admin':
            return jsonify({'ok': False, 'error': '需要管理员权限'}), 403
        return fn(*args, **kwargs)
    return wrapper


# ---------- router.db 读写 ----------
# 列顺序：设备名:管理IP:模型:账号组[:设备组]
#   第 4 列「账号组」要和 oxidized 配置里的 groups: 对应，决定用哪套登录密码
#   第 5 列「设备组」只在管理页面做归类，oxidized 的 csv 源只读 map 里的列，会忽略它
def parse_line(line):
    """把一行 router.db 解析成字典；返回 None 表示注释或空行"""
    s = line.strip()
    if not s or s.startswith('#'):
        return None
    parts = s.split(':')
    if len(parts) < 4:
        return None
    return {
        'name': parts[0].strip(),
        'ip': parts[1].strip(),
        'model': parts[2].strip(),
        'group': parts[3].strip(),
        'bgroup': parts[4].strip() if len(parts) > 4 else '',
        'raw': s,
    }


def read_devices():
    devices = []
    if not os.path.exists(ROUTER_DB):
        return devices
    with open(ROUTER_DB, 'r', encoding='utf-8') as f:
        for line in f:
            d = parse_line(line)
            if d:
                devices.append(d)
    return devices


def write_devices(devices):
    """原子替换：先写临时文件再 os.replace，Oxidized 不会读到写一半的文件

    没有设备组时仍然只写 4 列，保证和旧格式完全兼容。
    """
    tmp = ROUTER_DB + '.tmp'
    header = (
        '# Oxidized 设备清单  格式：设备名:管理IP:模型:账号组\n'
        '# 账号组对应 oxidized 配置里的 groups:，决定用哪套登录密码\n'
        '# 由管理页面维护，请勿手工修改；修改前会自动备份为 router.db.bak\n'
    )
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(header)
        for d in devices:
            f.write('{name}:{ip}:{model}:{group}\n'.format(**d))
    # 备份一份，改错了能退回去
    if os.path.exists(ROUTER_DB):
        with open(ROUTER_DB, 'r', encoding='utf-8') as src:
            old = src.read()
        with open(ROUTER_DB + '.bak', 'w', encoding='utf-8') as dst:
            dst.write(old)
    os.replace(tmp, ROUTER_DB)


# ---------- 设备组（树形分组，完全独立于 oxidized）----------
# 设计要点：
#   * router.db 保持 4 列不变，oxidized 的采集配置一个字都不用改
#   * 分组树存在 groups.json（支持任意层级），设备归属存在 device_groups.json
#   * 一个组里可以混放交换机 / AC / 防火墙，互不影响各自的账号组
GROUP_NAME_RE = re.compile(r'^[^:/"\'<>\r\n]{1,32}$')
GROUPS_FILE = os.path.join(CONFIG_DIR, 'groups.json')
DEVICE_GROUPS_FILE = os.path.join(CONFIG_DIR, 'device_groups.json')
MAX_GROUP_DEPTH = 8


def _new_gid():
    return uuid.uuid4().hex[:8]


def load_groups():
    """返回设备组树 [{'id','name','parent','note'}]；数据主存 SQLite"""
    raw = []
    try:
        if ncm_ext3 is not None:
            data = ncm_ext3.kv_json_get('groups.json', None)
        else:
            data = None
        if data is None:
            with open(GROUPS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get('nodes'), list):
            raw = data['nodes']
        elif isinstance(data, dict) and isinstance(data.get('groups'), list):
            # 兼容上一版扁平结构：每一项都变成根节点
            raw = [{'name': g.get('name'), 'note': (g or {}).get('note', '')}
                   for g in data['groups'] if isinstance(g, dict)]
    except Exception:
        return []

    nodes, seen = [], set()
    for n in raw:
        if not isinstance(n, dict):
            continue
        name = str(n.get('name') or '').strip()
        gid = str(n.get('id') or '').strip() or _new_gid()
        if not name or gid in seen:
            continue
        seen.add(gid)
        nodes.append({'id': gid, 'name': name,
                      'parent': str(n.get('parent') or '').strip(),
                      'note': str(n.get('note') or '')})
    return _clean_tree(nodes)


def _clean_tree(nodes):
    """兜底：parent 指向不存在的节点、或者成环，都当作根节点处理"""
    by_id = {n['id']: n for n in nodes}
    for n in nodes:
        cur, guard = n, 0
        while cur['parent']:
            if guard > MAX_GROUP_DEPTH or cur['parent'] not in by_id or cur['parent'] == n['id']:
                cur['parent'] = ''
                break
            cur = by_id[cur['parent']]
            guard += 1
    return nodes


def save_groups(nodes):
    if ncm_ext3 is not None:
        try:
            return ncm_ext3.kv_json_set('groups.json', {'nodes': nodes})
        except Exception:
            pass
    tmp = GROUPS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'nodes': nodes}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, GROUPS_FILE)


def load_device_groups():
    try:
        if ncm_ext3 is not None:
            data = ncm_ext3.kv_json_get('device_groups.json', None)
        else:
            data = None
        if data is None:
            with open(DEVICE_GROUPS_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get('devices'), dict):
            return {str(k): str(v) for k, v in data['devices'].items()}
    except Exception:
        pass
    return {}


def save_device_groups(mapping):
    if ncm_ext3 is not None:
        try:
            return ncm_ext3.kv_json_set('device_groups.json', {'devices': mapping})
        except Exception:
            pass
    tmp = DEVICE_GROUPS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'devices': mapping}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DEVICE_GROUPS_FILE)


def ensure_group_store(devices):
    """第一次使用时建文件；顺带把旧版写在 router.db 第 5 列的分组迁移过来"""
    if os.path.exists(DEVICE_GROUPS_FILE):
        return
    nodes = load_groups()
    assigned = {}
    for d in devices:
        old = (d.get('bgroup') or '').strip()
        if not old:
            continue
        hit = next((n for n in nodes if n['name'] == old and not n['parent']), None)
        if hit is None:
            hit = {'id': _new_gid(), 'name': old, 'parent': '', 'note': ''}
            nodes.append(hit)
        assigned[d['name']] = hit['id']
    save_groups(nodes)
    save_device_groups(assigned)


def group_descendants(nodes, gid):
    """返回该组及其所有子孙组的 id 集合"""
    kids = {}
    for n in nodes:
        kids.setdefault(n['parent'], []).append(n['id'])
    out, stack = set(), [gid]
    while stack:
        cur = stack.pop()
        if cur in out:
            continue
        out.add(cur)
        stack.extend(kids.get(cur, []))
    return out


def group_path(nodes, gid):
    """1号楼 / 1F / 东区 这种全路径，用于下拉框和提示"""
    by_id = {n['id']: n for n in nodes}
    parts, cur, guard = [], by_id.get(gid), 0
    while cur and guard < MAX_GROUP_DEPTH + 1:
        parts.append(cur['name'])
        cur = by_id.get(cur['parent'])
        guard += 1
    return ' / '.join(reversed(parts))


def ensure_group_path(path):
    """按「总公司/IT部/运维」这样的路径找节点，缺哪层就补哪层。

    返回 (gid, created)；路径不合法返回 ('', -1)。
    批量导入时用来支持每行自带分组路径，省得先手工建树。
    """
    names = [x.strip() for x in str(path or '').split('/') if x.strip()]
    if not names:
        return '', 0
    if len(names) > MAX_GROUP_DEPTH:
        return '', -1
    for name in names:
        if not GROUP_NAME_RE.match(name):
            return '', -1
    nodes = load_groups()
    parent, created = '', 0
    for name in names:
        hit = next((n for n in nodes if n['parent'] == parent and n['name'] == name), None)
        if hit is None:
            hit = {'id': _new_gid(), 'name': name, 'parent': parent, 'note': ''}
            nodes.append(hit)
            created += 1
        parent = hit['id']
    if created:
        save_groups(nodes)
    return parent, created


def validate_device(name, ip, model, group, devices, ignore_name=None):
    """返回 (是否通过, 错误信息)"""
    if not NAME_RE.match(name or ''):
        return False, '设备名只能包含字母、数字以及 . _ - @ # + ( )，且必须以字母或数字开头'
    if not IP_RE.match(ip or ''):
        return False, '管理 IP 格式不正确'
    octets = [int(x) for x in ip.split('.')]
    if any(o > 255 for o in octets):
        return False, '管理 IP 数值超出范围'
    if model not in MODELS:
        return False, '模型必须是：' + ', '.join(MODELS)
    if group not in GROUPS:
        return False, '账号组必须是：' + ', '.join(GROUPS)
    for d in devices:
        if d['name'] == name and name != ignore_name:
            return False, '设备名已存在：' + name
    return True, ''


def _norm_time(v):
    """把 oxidized 返回的时间统一成 2026-12-13 08:53:05 这种能直接看的格式"""
    s = str(v or '').strip()
    if not s:
        return ''
    s = s.replace('T', ' ')
    s = re.split(r'[+Z]|\sUTC', s)[0].strip()
    return s[:19]


def trigger_reload():
    """通知 Oxidized 重新读取 router.db；失败不影响写文件，页面会提示"""
    import urllib.request
    try:
        with urllib.request.urlopen(RELOAD_URL, timeout=8) as r:
            return r.status == 200
    except Exception:
        return False


def fetch_oxidized_status():
    """从 Oxidized 拉设备采集状态；拉不到就返回空，页面显示未采集"""
    import urllib.request
    try:
        with urllib.request.urlopen(NODES_URL, timeout=5) as r:
            data = json.loads(r.read().decode('utf-8'))
        out = {}
        for n in data:
            name = n.get('name')
            if not name:
                continue
            # nodes.json 的 last 是对象：{start, end, status, time(耗时秒数)}，
            # 顶层 time 才是采集结束时间；旧版误把耗时 6.15 当成时间戳显示
            last = n.get('last')
            if isinstance(last, dict):
                last = last.get('end') or last.get('start') or n.get('time') or ''
            elif not last:
                last = n.get('time') or ''
            last = _norm_time(last)

            # status 可能是字符串（success / no_connection …）也可能是对象
            st = n.get('status')
            st = st.lower() if isinstance(st, str) else ''
            if st and st not in ('success', 'no_change', 'ok', ''):
                status = 'bad'
            else:
                status = 'ok' if last else 'unknown'

            out[name] = {'last': last, 'status': status, 'raw': st or 'unknown'}
        return out
    except Exception:
        return {}


# ---------- Git 配置历史 ----------
def git(*args):
    try:
        p = subprocess.run(
            ['git', '-c', 'safe.directory=*', '-C', GIT_REPO] + list(args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=15,
        )
        return p.returncode, p.stdout
    except Exception:
        return 1, ''


def git_paths(name):
    """返回该设备在 Git 仓库里的候选路径。

    Oxidized 在 single_repo: true 且设备带分组时，会把配置存成 <分组>/<设备名>
    （见 oxidized 源码 output/git.rb 的 update / yield_repo_and_path）。
    所以只拿裸设备名去查会「查得到空结果但不报错」。
    这里按「分组前缀优先、裸名字兜底」返回，两种存放方式都能兼容。
    """
    for d in read_devices():
        if d['name'] == name:
            if d['group']:
                return ['{}/{}'.format(d['group'], name), name]
            break
    return [name]


def _parse_log(out):
    rows = []
    for line in out.strip().split('\n'):
        if not line:
            continue
        parts = line.split('|', 2)
        if len(parts) == 3:
            rows.append({'sha': parts[0], 'time': parts[1], 'msg': parts[2]})
    return rows


def git_versions(name):
    """返回该设备的提交历史 [(sha, 时间, 说明)]，最新在前"""
    if not os.path.exists(GIT_REPO):
        return []
    for path in git_paths(name):
        rc, out = git('log', '--format=%H|%ad|%s', '--date=iso', '--', path)
        rows = _parse_log(out) if rc == 0 else []
        if rows:
            return rows
    return []


def git_show(sha, name):
    """取某个版本的配置正文；路径同样要带分组前缀"""
    for path in git_paths(name):
        rc, out = git('show', '{}:{}'.format(sha, path))
        if rc == 0:
            return out
    return ''


_HUNK_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$')

# 段落边界判定：这些行只是分隔符 / 结构关键字，不能当作“所属段落”
_SECTION_SKIP = {'#', '!', 'return', 'end', 'exit', 'quit', 'next', 'finish', '}'}


def _indent(raw):
    """返回该行的缩进宽度；tab 按 4 个空格算，方便混用缩进的厂商。"""
    expanded = raw.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(' '))


def _section_for(lines, ln_1based, max_depth=3):
    """以「变更行」为起点，按缩进回溯祖先链，返回 根 › 枝 › 叶 形式的路径。

    为什么要看缩进而不是只看顶格：
      - H3C / 华为 / IOS：段落头顶格，段内缩进 1 层
            interface GigabitEthernet1/0/5
             port trunk permit vlan 100
        回溯结果就是 interface GigabitEthernet1/0/5

      - 飞塔 FortiOS：层级靠缩进表达
            config system interface
                edit "port1"
                    set ip 10.0.0.1 255.255.255.0
        只看顶格只能拿到 config system interface（丢掉 port1），
        回溯整条链才能得到 config system interface › edit "port1"

    顶格行只有在「下一行缩进更深」时才算段落头，否则它只是
    sysname / hostname 这类单行配置，不该被当成段落。
    """
    if not lines:
        return ''
    idx = min(max(ln_1based - 1, 0), len(lines) - 1)
    head = lines[idx].strip()
    if not head:
        return ''

    ind = _indent(lines[idx])
    if ind == 0:
        # 顶格行：只有当它下面挂了缩进行，才是真正的段落头
        if head in _SECTION_SKIP:
            return ''
        nxt = lines[idx + 1] if idx + 1 < len(lines) else ''
        if nxt.strip() and _indent(nxt) > 0:
            return head
        return ''

    path, cur = [], ind
    for i in range(idx - 1, -1, -1):
        raw = lines[i]
        s = raw.strip()
        if not s or s in _SECTION_SKIP:
            continue
        i_ind = _indent(raw)
        if i_ind < cur:
            path.append(s)
            cur = i_ind
            if cur == 0 or len(path) >= max_depth:
                break
    return ' › '.join(reversed(path))


def _diff_cells(a, b):
    """把两份文件对齐，展开成逐行的单元格。

    关键点：必须关掉 difflib 的 autojunk。
    autojunk 会在文件超过 200 行时，把「出现次数超过 1%」的行当成垃圾忽略。
    网络配置里 # / ' poe enable' / ' stp edged-port' 这类行重复成百上千次，
    一旦被忽略，对齐就失去锚点，整段会被误判成「全删 + 全加」——
    表现就是「明明没改的行也被标成新增」。
    """
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    cells = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == 'equal':
            for k in range(i2 - i1):
                cells.append({'kind': 'ctx', 'text': a[i1 + k],
                              'oline': i1 + k + 1, 'nline': j1 + k + 1})
        elif tag == 'delete':
            for k in range(i1, i2):
                cells.append({'kind': 'del', 'text': a[k], 'oline': k + 1, 'nline': None})
        elif tag == 'insert':
            for k in range(j1, j2):
                cells.append({'kind': 'add', 'text': b[k], 'oline': None, 'nline': k + 1})
        else:  # replace：先列旧行，再列新行，和 git 的顺序一致
            for k in range(i1, i2):
                cells.append({'kind': 'del', 'text': a[k], 'oline': k + 1, 'nline': None})
            for k in range(j1, j2):
                cells.append({'kind': 'add', 'text': b[k], 'oline': None, 'nline': k + 1})
    return cells


def _hunk_header(o_start, o_cnt, n_start, n_cnt):
    """拼 @@ -144,6 +144,7 @@，单行时省略 ,1，和 git 的习惯一致"""
    o = '-%d' % o_start if o_cnt == 1 else '-%d,%d' % (o_start, o_cnt)
    n = '+%d' % n_start if n_cnt == 1 else '+%d,%d' % (n_start, n_cnt)
    return '@@ %s %s @@' % (o, n)


def build_diff(old_text, new_text, context=3):
    """生成结构化 unified diff。

    返回的行有四种类型：
      - hunk：@@ -119,6 +119,7 @@ + 所属段落路径
      - ctx ：未变化的上下文行（每个变更块前后只保留 context 行）
      - add / del：新增 / 删除行

    每个内容行都带两边行号：oln（旧文件）、nln（新文件），
    前端用两列行号显示，避免「看不出这行到底属于哪一边」。
    context=0 时只输出变更行本身。
    """
    a = old_text.splitlines()
    b = new_text.splitlines()
    if a == b:
        return []
    cells = _diff_cells(a, b)
    idx = [i for i, c in enumerate(cells) if c['kind'] != 'ctx']
    if not idx:
        return []

    # 把变更行按 context 扩成块，重叠或相邻的合并
    groups, start, end = [], max(0, idx[0] - context), min(len(cells) - 1, idx[0] + context)
    for i in idx[1:]:
        s, e = max(0, i - context), min(len(cells) - 1, i + context)
        if s <= end + 1:
            end = max(end, e)
        else:
            groups.append((start, end))
            start, end = s, e
    groups.append((start, end))

    rows = []
    for gs, ge in groups:
        grp = cells[gs:ge + 1]
        ol = [c['oline'] for c in grp if c['oline'] is not None]
        nl = [c['nline'] for c in grp if c['nline'] is not None]
        prev = cells[gs - 1] if gs > 0 else None
        o_start = ol[0] if ol else ((prev['oline'] + 1) if prev and prev.get('oline') else 0)
        n_start = nl[0] if nl else ((prev['nline'] + 1) if prev and prev.get('nline') else 0)
        head = _hunk_header(o_start, len(ol), n_start, len(nl))

        # 段落归属：优先用本块第一处新增行，其次第一处删除行
        section = ''
        for c in grp:
            if c['kind'] == 'add':
                section = _section_for(b, c['nline'])
                break
        if not section:
            for c in grp:
                if c['kind'] == 'del':
                    section = _section_for(a, c['oline'])
                    break

        rows.append({'type': 'hunk', 'ln': None, 'oln': None, 'nln': None,
                     'range': head, 'section': section,
                     'text': head + (' ' + section if section else '')})
        for c in grp:
            rows.append({'type': c['kind'],
                         'ln': c['oline'] if c['kind'] == 'del' else c['nline'],
                         'oln': c['oline'], 'nln': c['nline'],
                         'text': c['text']})
    return rows


# ---------- 归档目录 ----------
def list_archive(name):
    d = os.path.join(ARCHIVE_DIR, name)
    if not os.path.isdir(d):
        return []
    files = []
    for p in sorted(glob.glob(os.path.join(d, '*'))):
        files.append({
            'name': os.path.basename(p),
            'size': os.path.getsize(p),
            'time': datetime.fromtimestamp(os.path.getmtime(p)).strftime('%Y-%m-%d %H:%M:%S'),
        })
    return files


# ================= 备份账号初始化模板库 =================
# 借鉴 NCM 规格书 §4「厂商账号初始化模板引擎」，但明确收窄边界：
#   * 模板是版本化的静态参考数据，不是 LLM 动态生成的命令
#   * 全部 status=reference（未经真实设备验证 / 未审核），execution=disabled
#   * 本页面只生成命令预览供人工核对，绝不登录设备、绝不执行任何 CLI 命令
#   * 不接收也不生成真实密码，命令里一律用 <BACKUP_PASSWORD> 占位
BOOTSTRAP_TEMPLATES = [
    {
        'id': 'huawei_vrp_readonly', 'vendor': 'Huawei', 'platform': 'VRP',
        'models': 'S / CE / USG 系列（VRP5 / VRP8 需分别核对）',
        'version_range': '需按现场版本验证', 'template_version': '1.0.0',
        'status': 'reference', 'risk_level': 'high',
        'test_status': '未经真实设备验证', 'approved_by': '—',
        'default_username': 'oxibackuser', 'execution': 'disabled',
        'create_commands': [
            'system-view',
            'aaa',
            'local-user oxibackuser password irreversible-cipher <BACKUP_PASSWORD>',
            'local-user oxibackuser service-type ssh',
            'local-user oxibackuser state block fail-times 3 interval 5',
            'quit',
            'ssh user oxibackuser authentication-type password',
            'ssh user oxibackuser service-type snetconf',
            'quit',
            'save',
        ],
        'validation_commands': [
            'display current-configuration',
            'display version',
            'display local-user username oxibackuser',
        ],
        'readonly_note': 'VRP 的用户级别 / 任务组 / 命令授权随版本差异很大，不得假定 privilege level 1（或 3）'
                         '一定能读取完整配置。必须按现场版本核对 local-user 的 privilege level、'
                         'command-privilege 或 task-group 授权，并在验证阶段用专用账号实际读取配置。',
        'rollback_note': '默认不自动回滚。确认账号确由本次操作创建且用户授权后，方可人工删除：'
                         'undo local-user oxibackuser / undo ssh user oxibackuser。',
    },
    {
        'id': 'h3c_comware_network_operator', 'vendor': 'H3C', 'platform': 'Comware',
        'models': 'S / MSR 系列（Comware 7 为主）',
        'version_range': '需按现场版本验证', 'template_version': '1.0.0',
        'status': 'reference', 'risk_level': 'high',
        'test_status': '未经真实设备验证', 'approved_by': '—',
        'default_username': 'oxibackuser', 'execution': 'disabled',
        'create_commands': [
            'system-view',
            'local-user oxibackuser class manage',
            'password simple <BACKUP_PASSWORD>',
            'service-type ssh',
            'authorization-attribute user-role network-operator',
            'quit',
            'save force',
        ],
        'validation_commands': [
            'display current-configuration',
            'display version',
            'display local-user user-name oxibackuser',
        ],
        'readonly_note': 'network-operator 在多数 Comware 7 版本可读取配置，但不同系列 / 版本的角色权限'
                         '并不一致，需现场验证。禁止使用 network-admin。',
        'rollback_note': '默认不自动回滚；人工执行 undo local-user oxibackuser class manage。',
    },
    {
        'id': 'cisco_ios_parser_view', 'vendor': 'Cisco', 'platform': 'IOS / IOS-XE',
        'models': ' Catalyst / ISR 系列',
        'version_range': '需按现场版本验证', 'template_version': '1.0.0',
        'status': 'reference', 'risk_level': 'high',
        'test_status': '未经真实设备验证', 'approved_by': '—',
        'default_username': 'oxibackuser', 'execution': 'disabled',
        'create_commands': [
            'configure terminal',
            'aaa new-model',
            'parser view OXIBACKUSER-READONLY',
            ' secret <VIEW_PASSWORD>',
            ' commands exec include show running-config',
            ' commands exec include show version',
            ' commands exec include show startup-config',
            'exit',
            'username oxibackuser view OXIBACKUSER-READONLY secret <BACKUP_PASSWORD>',
            'end',
            'write memory',
        ],
        'validation_commands': [
            'show running-config',
            'show version',
            'show parser view',
        ],
        'readonly_note': '避免默认 privilege 15。优先使用经过验证的 Parser View 或 AAA 命令授权；'
                         '不能把 privilege 1 等同于完整只读配置权限。',
        'rollback_note': '默认不自动回滚；人工执行 no username oxibackuser / no parser view OXIBACKUSER-READONLY。',
    },
    {
        'id': 'fortios_super_read_only', 'vendor': 'Fortinet', 'platform': 'FortiOS',
        'models': 'FortiGate 系列',
        'version_range': '需按现场版本验证', 'template_version': '1.0.0',
        'status': 'reference', 'risk_level': 'high',
        'test_status': '未经真实设备验证', 'approved_by': '—',
        'default_username': 'oxibackuser', 'execution': 'disabled',
        'create_commands': [
            'config system admin',
            ' edit oxibackuser',
            '  set accprofile super_read_only',
            '  set password <BACKUP_PASSWORD>',
            '  set trusthost1 <采集服务器IP> 255.255.255.255',
            ' next',
            'end',
        ],
        'validation_commands': [
            'show full-configuration',
            'get system status',
            'show system admin oxibackuser',
        ],
        'readonly_note': '使用 super_read_only 等经过版本验证的只读管理权限，禁止 super_admin；'
                         'trusted hosts 必须限制为采集服务器 IP。不同版本可读命令可能不同。',
        'rollback_note': '默认不自动回滚；人工执行 config system admin / delete oxibackuser / end。',
    },
    {
        'id': 'juniper_junos_readonly', 'vendor': 'Juniper', 'platform': 'JunOS',
        'models': '需现场确认', 'version_range': '需按现场版本验证',
        'template_version': '0.1.0', 'status': 'reference', 'risk_level': 'high',
        'test_status': '未经真实设备验证', 'approved_by': '—',
        'default_username': 'oxibackuser', 'execution': 'disabled',
        'create_commands': [], 'validation_commands': ['show configuration', 'show version'],
        'readonly_note': '目标是使用 login class view 或经验证的只读权限。当前部署未接入 JunOS 设备，'
                         '没有经过真实设备验证，因此不提供可执行命令，进入手动模式。',
        'rollback_note': '默认不自动回滚。',
    },
    {
        'id': 'ruijie_rgos_readonly', 'vendor': 'Ruijie', 'platform': 'RGOS',
        'models': '需现场确认', 'version_range': '需按现场版本验证',
        'template_version': '0.1.0', 'status': 'reference', 'risk_level': 'high',
        'test_status': '未经真实设备验证', 'approved_by': '—',
        'default_username': 'oxibackuser', 'execution': 'disabled',
        'create_commands': [], 'validation_commands': ['show running-config'],
        'readonly_note': '需根据具体型号、RGOS 版本及账号权限机制开发模板；没有明确匹配的设备进入手动模式。',
        'rollback_note': '默认不自动回滚。',
    },
]

BOOTSTRAP_ACTIONS = {
    'login': '登录', 'login_failed': '登录失败', 'logout': '登出',
    'password_change': '修改密码', 'user_add': '新增账号', 'user_edit': '修改账号',
    'user_delete': '删除账号', 'device_add': '新增设备', 'device_edit': '修改设备',
    'device_delete': '删除设备', 'device_bulk': '批量导入', 'device_move': '移动设备',
    'group_add': '新增分组', 'group_edit': '修改分组', 'group_delete': '删除分组',
    'reload': '重载 Oxidized', 'bootstrap_preview': '生成初始化命令预览',
    'device_detail_view': '查看设备详情', 'audit_export': '导出审计日志',
    'system_config_update': '修改系统配置', 'notify_test': '通知渠道测试',
    'monitor_run': '手动执行监控巡检', 'archive_cleanup': '归档清理',
    'ai_analyze': 'AI 配置分析', 'ai_models_update': '更新 AI 模型列表',
    'ldap_user_import': '导入域账号', 'zabbix_enable': '启用 Zabbix 监控',
    'zabbix_template_download': '下载 Zabbix 模板', 'zabbix_template_import': '导入 Zabbix 模板',
    'db_backup': '备份平台数据', 'db_restore': '恢复平台数据',
    'device_clone': '主机克隆', 'login_ldap': '域账号登录',
}


def system_health():
    """聚合各组件真实状态，供「系统状态」页使用（不只看 HTTP 200）"""
    import urllib.request
    comp = {}

    nodes, ox_ok = [], False
    try:
        with urllib.request.urlopen(NODES_URL, timeout=5) as r:
            nodes = json.loads(r.read().decode('utf-8'))
        ox_ok = isinstance(nodes, list)
    except Exception:
        pass
    comp['oxidized'] = {'ok': ox_ok, 'detail': ('REST 可达，返回 %d 个采集节点' % len(nodes)) if ox_ok else '无法连接 Oxidized REST'}

    devices = read_devices()
    comp['router_db'] = {'ok': os.path.isfile(ROUTER_DB),
                         'detail': '%d 台设备 · %s' % (len(devices), ROUTER_DB)}
    rc, head = git('rev-parse', '--short', 'HEAD')
    comp['git_repo'] = {'ok': rc == 0, 'detail': ('HEAD ' + head.strip()) if rc == 0 else 'Git 仓库不可读'}
    try:
        arch = sum(len(list_archive(d['name'])) for d in devices)
        comp['archive'] = {'ok': os.path.isdir(ARCHIVE_DIR),
                           'detail': '%d 个归档文件 · %s' % (arch, ARCHIVE_DIR)}
    except Exception:
        comp['archive'] = {'ok': False, 'detail': '归档目录不可读'}
    _acount = ncm_ext.audit_count() if ncm_ext is not None else len(load_audit(AUDIT_LIMIT))
    comp['audit'] = {'ok': True, 'detail': '%d 条记录 · %s（SQLite）' % (_acount, AUDIT_FILE)}

    status = fetch_oxidized_status()
    stat = {'ok': 0, 'bad': 0, 'unknown': 0}
    for d in devices:
        st = status.get(d['name'], {}).get('status', 'unknown')
        stat[st if st in stat else 'unknown'] += 1
    return {'ok': all(v['ok'] for v in comp.values()), 'components': comp,
            'devices': len(devices), 'nodes': len(nodes), 'collection': stat,
            'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}


def first_backup_check(name):
    """首次备份验证：综合采集队列、执行状态、Git 版本、归档文件判断（§11.2）"""
    devices = read_devices()
    d = next((x for x in devices if x['name'] == name), None)
    if not d:
        return None
    status = fetch_oxidized_status()
    st = status.get(name, {})
    vers = git_versions(name)
    arch = list_archive(name)
    in_queue = name in status
    checks = [
        {'key': 'in_list', 'label': '已写入设备清单 router.db', 'status': 'pass',
         'detail': '%s:%s:%s:%s' % (d['name'], d['ip'], d['model'], d['group'])},
        {'key': 'in_queue', 'label': '已进入 Oxidized 采集队列', 'status': 'pass' if in_queue else 'warn',
         'detail': 'nodes.json 中' + ('存在' if in_queue else '未找到') + '该节点'},
        {'key': 'collection', 'label': '采集执行状态', 'status':
             'pass' if st.get('status') == 'ok' else ('fail' if st.get('status') == 'bad' else 'warn'),
         'detail': (('最近采集 %s' % st['last']) if st.get('last') else '尚无采集记录')
                   + (' · Oxidized 状态 ' + st['raw'] if st.get('raw') else '')},
        {'key': 'git', 'label': 'Git 仓库存在配置版本', 'status': 'pass' if vers else 'warn',
         'detail': '%d 个版本' % len(vers) + (('，最新 ' + vers[0]['time']) if vers else '（无配置变化时允许没有新提交）')},
        {'key': 'archive', 'label': '归档目录生成配置快照', 'status': 'pass' if arch else 'warn',
         'detail': '%d 个文件' % len(arch)},
    ]
    bad = [c for c in checks if c['status'] == 'fail']
    pending = [c for c in checks if c['status'] == 'warn']
    verdict = 'failed' if bad else ('pending' if pending else 'passed')
    return {'checks': checks, 'verdict': verdict, 'versions': vers[:5],
            'version_count': len(vers), 'archive': arch,
            'last': st.get('last', ''), 'collection_status': st.get('status', 'unknown')}


# ================= 页面与 API =================

# ---- 登录 / 登出 / 当前用户 ----
@app.route('/login')
def login_page():
    return render_template('login.html')


@app.route('/api/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    if _login_locked(username):
        return jsonify({'ok': False, 'error': '密码错误次数过多，请 60 秒后再试'}), 429
    user = next((u for u in _load_users() if u['username'] == username), None)
    ldap_login = False
    if not user or not check_password_hash(user['password_hash'], password):
        # 本地账号校验失败时，尝试 LDAP / AD 域账号（未启用或不可用时立即返回）
        if ncm_ext2 is not None:
            try:
                ok, role, display, msg = ncm_ext2.ldap_authenticate(username, password)
                if ok:
                    cfg = ncm_ext.load_config().get('ldap', {}) if ncm_ext else {}
                    if cfg.get('auto_create', False):
                        ncm_ext2.ldap_sync_user(username, role, display)
                    # 已在平台导入并授权的域账号，auto_create 关闭时同样允许登录
                    existing = next((u for u in _load_users() if u['username'] == username), None)
                    if existing and existing.get('source') == 'ldap':
                        user = existing
                        ldap_login = True
                        audit('login_ldap', username, {'role': user.get('role'), 'detail': msg})
            except Exception:
                pass
        if not ldap_login:
            _note_failed(username)
            audit('login_failed', username, {'reason': '用户名或密码错误'}, 'failed')
            return jsonify({'ok': False, 'error': '用户名或密码错误'}), 401
    _failed.pop(username, None)
    session.clear()
    session['user'] = username
    session['ldap'] = bool(ldap_login or (user or {}).get('source') == 'ldap')
    audit('login', username)
    perms = ncm_ext2.permissions_of(user['role']) if ncm_ext2 is not None else []
    return jsonify({'ok': True, 'username': username, 'role': user['role'],
                    'permissions': perms, 'source': (user or {}).get('source', 'local')})


@app.route('/api/logout', methods=['POST'])
def api_logout():
    audit('logout', session.get('user', '-'))
    session.clear()
    return jsonify({'ok': True})


@app.route('/api/me')
@require_auth
def api_me():
    u = current_user()
    perms = ncm_ext2.permissions_of(u['role']) if ncm_ext2 is not None else []
    return jsonify({'ok': True, 'username': u['username'], 'role': u['role'],
                    'permissions': perms, 'source': u.get('source', 'local')})


@app.route('/api/change_password', methods=['POST'])
@require_auth
def api_change_password():
    """任何登录用户都能改自己的密码：必须提供正确的旧密码 + 新密码两次一致。"""
    data = request.get_json(silent=True) or {}
    old = data.get('old_password') or ''
    new = data.get('new_password') or ''
    confirm = data.get('confirm_password') or ''
    if len(new) < 8:
        return jsonify({'ok': False, 'error': '新密码至少 8 位'}), 400
    if new != confirm:
        return jsonify({'ok': False, 'error': '两次输入的新密码不一致'}), 400
    users = _load_users()
    me = current_user()['username']
    hit = next((u for u in users if u['username'] == me), None)
    if not hit or not check_password_hash(hit['password_hash'], old):
        return jsonify({'ok': False, 'error': '旧密码不正确'}), 400
    hit['password_hash'] = generate_password_hash(new)
    _save_users(users)
    audit('password_change', me)
    return jsonify({'ok': True})


# ---- 账号管理（仅管理员）----
@app.route('/api/users')
@require_admin
def api_users():
    users = _load_users()
    pub = ncm_ext3.user_public if ncm_ext3 is not None else (
        lambda u: {'username': u['username'], 'role': u['role']})
    return jsonify({'ok': True, 'users': [pub(u) for u in users], 'roles': list(all_roles())})


@app.route('/api/users', methods=['POST'])
@require_admin
def api_user_add():
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    role = data.get('role') or 'user'
    if not USER_RE.match(username):
        return jsonify({'ok': False, 'error': '用户名 3-32 位，字母开头，只能是字母数字点横线_下划线'}), 400
    if len(password) < 8:
        return jsonify({'ok': False, 'error': '密码至少 8 位'}), 400
    if role not in all_roles():
        return jsonify({'ok': False, 'error': '未知角色：' + str(role)}), 400
    users = _load_users()
    if any(u['username'] == username for u in users):
        return jsonify({'ok': False, 'error': '用户名已存在：' + username}), 400
    users.append({'username': username, 'password_hash': generate_password_hash(password),
                 'role': role, 'source': 'local', 'display': ''})
    _save_users(users)
    audit('user_add', username, {'role': role})
    return jsonify({'ok': True, 'username': username})


@app.route('/api/users/<username>', methods=['PUT'])
@require_admin
def api_user_edit(username):
    """改密码和/或角色；不改用户名（改名=删除重建）"""
    data = request.get_json(silent=True) or {}
    password = data.get('password') or ''
    role = data.get('role') or ''
    if password and len(password) < 8:
        return jsonify({'ok': False, 'error': '密码至少 8 位'}), 400
    perms = data.get('permissions')
    enabled = data.get('enabled')
    if role and role not in all_roles():
        return jsonify({'ok': False, 'error': '未知角色：' + str(role)}), 400
    users = _load_users()
    hit = next((u for u in users if u['username'] == username), None)
    if not hit:
        return jsonify({'ok': False, 'error': '账号不存在'}), 404
    # 不能把最后一个管理员降级，否则没人能管账号了
    if hit['role'] == 'admin' and role == 'user':
        admins = [u for u in users if u['role'] == 'admin']
        if len(admins) <= 1:
            return jsonify({'ok': False, 'error': '不能降级唯一的管理员'}), 400
    if password:
        hit['password_hash'] = generate_password_hash(password)
    if role:
        hit['role'] = role
    if isinstance(perms, list):
        hit['permissions'] = [str(x) for x in perms]
    if enabled is not None:
        hit['enabled'] = 1 if enabled else 0
    _save_users(users)
    audit('user_edit', username, {'password_changed': bool(password), 'role': role})
    return jsonify({'ok': True})


@app.route('/api/users/<username>', methods=['DELETE'])
@require_admin
def api_user_delete(username):
    me = current_user()['username']
    if username == me:
        return jsonify({'ok': False, 'error': '不能删除当前登录的账号'}), 400
    users = _load_users()
    hit = next((u for u in users if u['username'] == username), None)
    if not hit:
        return jsonify({'ok': False, 'error': '账号不存在'}), 404
    if hit['role'] == 'admin':
        admins = [u for u in users if u['role'] == 'admin']
        if len(admins) <= 1:
            return jsonify({'ok': False, 'error': '不能删除唯一的管理员'}), 400
    _save_users([u for u in users if u['username'] != username])
    audit('user_delete', username)
    return jsonify({'ok': True})


@app.route('/')
@require_auth
def index():
    return render_template('index.html')


@app.route('/api/devices')
@require_auth
def api_devices():
    devices = read_devices()
    ensure_group_store(devices)
    status = fetch_oxidized_status()
    assigned = load_device_groups()
    nodes = load_groups()
    known = {n['id'] for n in nodes}
    for d in devices:
        d.update(status.get(d['name'], {'last': '', 'status': 'unknown'}))
        gid = assigned.get(d['name'], '')
        # 分组被删掉后可能留下失效的 gid，这种一律当作未分组，免得设备在树上“消失”
        d['gid'] = gid if gid in known else ''
    return jsonify({
        'devices': devices,
        'total': len(devices),
        'nodes': nodes,
        'ungrouped': sum(1 for d in devices if not d['gid']),
    })


@app.route('/api/devices', methods=['POST'])
@require_auth
def api_add():
    data = request.get_json(silent=True) or {}
    name = data.get('name', '').strip()
    ip = data.get('ip', '').strip()
    model = data.get('model', '').strip()
    group = data.get('group', '').strip()
    gid = data.get('gid', '').strip()
    # 选中的分组必须真实存在，避免设备挂到一个不存在的部门下
    if gid and not any(n['id'] == gid for n in load_groups()):
        return jsonify({'ok': False, 'error': '所选分组不存在，请刷新页面重试'}), 400
    with lock:
        devices = read_devices()
        ok, err = validate_device(name, ip, model, group, devices)
        if not ok:
            return jsonify({'ok': False, 'error': err}), 400
        devices.append({'name': name, 'ip': ip, 'model': model, 'group': group})
        write_devices(devices)
    if gid:
        assigned = load_device_groups()
        assigned[name] = gid
        save_device_groups(assigned)
    reloaded = trigger_reload()
    audit('device_add', name, {'ip': ip, 'model': model, 'group': group}, 'ok' if reloaded else 'warn')
    return jsonify({'ok': True, 'reloaded': reloaded, 'name': name, 'gid': gid})


@app.route('/api/devices/bulk', methods=['POST'])
@require_auth
def api_bulk():
    """批量导入：每行 设备名:IP:模型:账号组[:分组路径]

    分组路径支持「总公司/IT部/运维」这种写法，缺的层级会自动创建；
    没写第 5 段的设备，用请求里传的 gid（整批默认分组）。
    """
    data = request.get_json(silent=True) or {}
    text = data.get('text', '')
    gid = data.get('gid', '').strip()
    if gid and not any(n['id'] == gid for n in load_groups()):
        return jsonify({'ok': False, 'error': '所选分组不存在，请刷新页面重试'}), 400
    with lock:
        devices = read_devices()
        existing = {d['name'] for d in devices}
        added, skipped, want = [], [], {}
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith('#'):
                continue
            parts = [x.strip() for x in s.split(':')]
            if len(parts) < 4:
                skipped.append({'line': s, 'reason': '格式不对，应为 设备名:IP:模型:账号组[:分组路径]'})
                continue
            name, ip, model, group = parts[:4]
            ok, err = validate_device(name, ip, model, group, devices)
            if not ok:
                skipped.append({'line': s, 'reason': err})
                continue
            devices.append({'name': name, 'ip': ip, 'model': model, 'group': group})
            existing.add(name)
            added.append(name)
            if len(parts) > 4 and parts[4]:
                want[name] = parts[4]
        if added:
            write_devices(devices)

    created_nodes, assigned_to = 0, 0
    if added:
        assigned = load_device_groups()
        for n in added:
            target = ''
            if want.get(n):
                target, created = ensure_group_path(want[n])
                if created < 0:
                    skipped.append({'line': n, 'reason': '分组路径不合法（层级过深或有非法字符），已导入但未分组'})
                    continue
                created_nodes += created
            elif gid:
                target = gid
            if target:
                assigned[n] = target
                assigned_to += 1
        if assigned_to:
            save_device_groups(assigned)

    reloaded = trigger_reload() if added else True
    audit('device_bulk', '批量导入', {'added': len(added), 'skipped': len(skipped), 'reloaded': reloaded})
    return jsonify({'ok': True, 'added': added, 'skipped': skipped, 'reloaded': reloaded,
                    'grouped': assigned_to, 'created_groups': created_nodes})


@app.route('/api/devices/<name>', methods=['PUT'])
@require_auth
def api_edit(name):
    data = request.get_json(silent=True) or {}
    ip = data.get('ip', '').strip()
    model = data.get('model', '').strip()
    group = data.get('group', '').strip()
    gid = data.get('gid')          # 不传表示不改分组，传空串表示移出分组
    with lock:
        devices = read_devices()
        hit = next((d for d in devices if d['name'] == name), None)
        if not hit:
            return jsonify({'ok': False, 'error': '设备不存在：' + name}), 404
        ok, err = validate_device(name, ip, model, group, devices, ignore_name=name)
        if not ok:
            return jsonify({'ok': False, 'error': err}), 400
        hit['ip'], hit['model'], hit['group'] = ip, model, group
        write_devices(devices)
    if gid is not None:
        gid = str(gid).strip()
        if gid and not any(n['id'] == gid for n in load_groups()):
            return jsonify({'ok': False, 'error': '分组不存在'}), 400
        assigned = load_device_groups()
        if gid:
            assigned[name] = gid
        else:
            assigned.pop(name, None)
        save_device_groups(assigned)
    reloaded = trigger_reload()
    audit('device_edit', name, {'ip': ip, 'model': model, 'group': group})
    return jsonify({'ok': True, 'reloaded': reloaded})


@app.route('/api/devices/<name>', methods=['DELETE'])
@require_auth
def api_delete(name):
    with lock:
        devices = read_devices()
        before = len(devices)
        devices = [d for d in devices if d['name'] != name]
        if len(devices) == before:
            return jsonify({'ok': False, 'error': '设备不存在'}), 404
        write_devices(devices)
        assigned = load_device_groups()
        if assigned.pop(name, None) is not None:
            save_device_groups(assigned)
    reloaded = trigger_reload()
    audit('device_delete', name)
    return jsonify({'ok': True, 'reloaded': reloaded})


@app.route('/api/reload', methods=['POST'])
@require_auth
def api_reload():
    ok = trigger_reload()
    audit('reload', 'oxidized', None, 'ok' if ok else 'failed')
    return jsonify({'ok': ok})


# ---------- 设备组 API（树形结构，与 oxidized 无关）----------
# 增删改分组、移动设备都不需要通知 oxidized：router.db 里只有 4 列，
# 分组信息存在 groups.json / device_groups.json。

@app.route('/api/groups')
@require_auth
def api_groups():
    devices = read_devices()
    ensure_group_store(devices)
    nodes = load_groups()
    assigned = load_device_groups()
    own = {}
    for d in devices:
        gid = assigned.get(d['name'])
        if gid:
            own[gid] = own.get(gid, 0) + 1
    out = []
    for n in nodes:
        desc = group_descendants(nodes, n['id'])
        out.append({
            'id': n['id'], 'name': n['name'], 'parent': n['parent'], 'note': n['note'],
            'own': own.get(n['id'], 0),
            'count': sum(own.get(x, 0) for x in desc),
            'path': group_path(nodes, n['id']),
        })
    ungrouped = sum(1 for d in devices if not assigned.get(d['name']))
    return jsonify({'nodes': out, 'ungrouped': ungrouped, 'total': len(devices)})


@app.route('/api/groups', methods=['POST'])
@require_auth
def api_group_add():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    note = (data.get('note') or '').strip()
    parent = (data.get('parent') or '').strip()
    if not GROUP_NAME_RE.match(name):
        return jsonify({'ok': False, 'error': '分组名 1-32 个字符，不能包含冒号、斜杠、引号、尖括号'}), 400
    nodes = load_groups()
    by_id = {n['id']: n for n in nodes}
    if parent and parent not in by_id:
        return jsonify({'ok': False, 'error': '上级分组不存在'}), 400
    if parent and len(group_path(nodes, parent).split(' / ')) >= MAX_GROUP_DEPTH:
        return jsonify({'ok': False, 'error': '最多支持 %d 层分组' % MAX_GROUP_DEPTH}), 400
    if any(n['name'] == name and n['parent'] == parent for n in nodes):
        return jsonify({'ok': False, 'error': '同一层下已有同名分组：' + name}), 400
    node = {'id': _new_gid(), 'name': name, 'parent': parent, 'note': note}
    nodes.append(node)
    save_groups(nodes)
    audit('group_add', name, {'parent': parent})
    return jsonify({'ok': True, 'id': node['id'], 'name': name})


@app.route('/api/groups/<gid>', methods=['PUT'])
@require_auth
def api_group_edit(gid):
    data = request.get_json(silent=True) or {}
    nodes = load_groups()
    hit = next((n for n in nodes if n['id'] == gid), None)
    if hit is None:
        return jsonify({'ok': False, 'error': '分组不存在'}), 404
    name = (data.get('name') or hit['name']).strip()
    if not GROUP_NAME_RE.match(name):
        return jsonify({'ok': False, 'error': '分组名 1-32 个字符，不能包含冒号、斜杠、引号、尖括号'}), 400
    if any(n['name'] == name and n['parent'] == hit['parent'] and n['id'] != gid for n in nodes):
        return jsonify({'ok': False, 'error': '同一层下已有同名分组：' + name}), 400
    hit['name'] = name
    if data.get('note') is not None:
        hit['note'] = str(data.get('note')).strip()
    save_groups(nodes)
    audit('group_edit', gid, {'name': name})
    return jsonify({'ok': True})


@app.route('/api/groups/<gid>', methods=['DELETE'])
@require_auth
def api_group_delete(gid):
    nodes = load_groups()
    if not any(n['id'] == gid for n in nodes):
        return jsonify({'ok': False, 'error': '分组不存在'}), 404
    doomed = group_descendants(nodes, gid)
    save_groups([n for n in nodes if n['id'] not in doomed])
    assigned = load_device_groups()
    changed = False
    for k, v in list(assigned.items()):
        if v in doomed:
            assigned.pop(k, None)
            changed = True
    if changed:
        save_device_groups(assigned)
    audit('group_delete', gid, {'removed': len(doomed), 'devices_unassigned': changed})
    return jsonify({'ok': True, 'removed': len(doomed)})


@app.route('/api/devices/<name>/group', methods=['PUT'])
@require_auth
def api_device_move(name):
    """把设备挂到某个分组节点；gid 传空字符串表示移出分组"""
    data = request.get_json(silent=True) or {}
    gid = (data.get('gid') or '').strip()
    devices = read_devices()
    if not any(d['name'] == name for d in devices):
        return jsonify({'ok': False, 'error': '设备不存在：' + name}), 404
    assigned = load_device_groups()
    if gid:
        if not any(n['id'] == gid for n in load_groups()):
            return jsonify({'ok': False, 'error': '分组不存在'}), 400
        assigned[name] = gid
    else:
        assigned.pop(name, None)
    save_device_groups(assigned)
    audit('device_move', name, {'gid': gid or '未分组'})
    return jsonify({'ok': True})


@app.route('/api/versions/<name>')
@require_auth
def api_versions(name):
    rows = git_versions(name)
    return jsonify({'versions': rows})


@app.route('/api/diff/<name>')
@require_auth
def api_diff(name):
    vers = git_versions(name)
    if len(vers) == 0:
        return jsonify({'ok': False, 'error': '该设备还没有配置历史，等第一次采集完成后再看'})
    new_sha = request.args.get('new', vers[0]['sha'])
    old_sha = request.args.get('old', vers[1]['sha'] if len(vers) > 1 else vers[0]['sha'])
    # 上下文行数：0 = 只看变更行；默认 3 行，和 git diff 的习惯一致
    try:
        ctx = max(0, min(int(request.args.get('ctx', 3)), 50))
    except (TypeError, ValueError):
        ctx = 3
    new_text = git_show(new_sha, name)
    old_text = git_show(old_sha, name)
    lines = build_diff(old_text, new_text, context=ctx)
    return jsonify({
        'ok': True,
        'lines': lines,
        'added': sum(1 for x in lines if x['type'] == 'add'),
        'removed': sum(1 for x in lines if x['type'] == 'del'),
        'context': ctx,
        'new': next((v for v in vers if v['sha'] == new_sha), {}),
        'old': next((v for v in vers if v['sha'] == old_sha), {}),
        'versions': vers,
    })


@app.route('/api/config/<name>')
@require_auth
def api_config(name):
    """取某个版本的完整配置正文，供「配置内容」模式使用。"""
    vers = git_versions(name)
    if len(vers) == 0:
        return jsonify({'ok': False, 'error': '该设备还没有配置历史，等第一次采集完成后再看'})
    sha = request.args.get('ver') or vers[0]['sha']
    text = git_show(sha, name)
    if not text:
        return jsonify({'ok': False, 'error': '读取该版本的配置内容失败'})
    return jsonify({
        'ok': True,
        'content': text,
        'lines': text.count('\n') + (0 if text.endswith('\n') else 1),
        'ver': next((v for v in vers if v['sha'] == sha), {}),
        'versions': vers,
    })


@app.route('/api/archive/<name>')
@require_auth
def api_archive(name):
    return jsonify({'files': list_archive(name)})


@app.route('/api/archive/<name>/<filename>')
@require_auth
def api_archive_file(name, filename):
    """下载归档的配置文件"""
    from flask import send_file
    path = os.path.join(ARCHIVE_DIR, name, filename)
    if not os.path.isfile(path):
        return jsonify({'ok': False, 'error': '文件不存在'}), 404
    return send_file(path, as_attachment=True)


# ---- 系统状态 / 健康检查 ----
@app.route('/api/health')
@require_auth
def api_health():
    return jsonify(system_health())


@app.route('/api/oxidized/status')
@require_auth
def api_oxidized_status():
    status = fetch_oxidized_status()
    devices = read_devices()
    rows = []
    for d in devices:
        s = status.get(d['name'], {'last': '', 'status': 'unknown'})
        rows.append({'name': d['name'], 'ip': d['ip'], 'model': d['model'],
                     'group': d['group'], 'last': s['last'], 'status': s['status'],
                     'raw': s.get('raw', ''), 'in_queue': d['name'] in status})
    return jsonify({'ok': True, 'reachable': bool(status), 'total': len(rows), 'rows': rows})


# ---- 设备详情（借鉴规格书 §12.1 的信息卡片 + §11.2 首次备份验证）----
@app.route('/api/device/<name>/detail')
@require_auth
def api_device_detail(name):
    devices = read_devices()
    d = next((x for x in devices if x['name'] == name), None)
    if not d:
        return jsonify({'ok': False, 'error': '设备不存在'}), 404
    nodes = load_groups()
    assigned = load_device_groups()
    gid = assigned.get(name, '')
    path = group_path(nodes, gid) if gid and any(n['id'] == gid for n in nodes) else ''
    fb = first_backup_check(name)
    # 账号组：只暴露组名与用户名，绝不返回 config 里的明文密码（§7.3）
    creds = _group_credential_view(d['group'])
    audit('device_detail_view', name)
    return jsonify({'ok': True, 'device': d, 'group_path': path or '未分组',
                    'credential': creds, 'first_backup': fb})


def _group_credential_view(group):
    """从 oxidized config 里只读出账号组用户名，密码一律不返回"""
    cfg = os.path.join(CONFIG_DIR, 'config')
    username = ''
    try:
        with open(cfg, 'r', encoding='utf-8') as f:
            lines = f.read().splitlines()
        inside = False
        for ln in lines:
            if re.match(r'^groups:\s*$', ln):
                inside = True
                continue
            if inside and ln and not ln.startswith(' ') and not ln.startswith('#'):
                break
            if inside and re.match(r'^  ' + re.escape(group) + r':\s*$', ln):
                for sub in lines[lines.index(ln) + 1:lines.index(ln) + 8]:
                    m = re.match(r'^\s+username:\s*(.+)$', sub)
                    if m:
                        username = m.group(1).strip()
                        break
                    if re.match(r'^  \S', sub):
                        break
                break
    except Exception:
        pass
    return {'group': group, 'username': username or '未配置',
            'password': '（不显示，仍由 /opt/oxidized-backup/config/config 管控）'}


# ---- 版本化厂商模板库 / 命令预览（只预览，不执行）----
@app.route('/api/bootstrap/templates')
@require_auth
def api_bootstrap_templates():
    return jsonify({'ok': True, 'templates': BOOTSTRAP_TEMPLATES,
                    'execution': 'disabled',
                    'notice': '模板均为参考（未经真实设备验证 / 未审核），系统不会登录设备或执行任何命令'})


@app.route('/api/bootstrap/preview', methods=['POST'])
@require_auth
def api_bootstrap_preview():
    """生成初始化命令计划；不连接设备、不执行命令、不接收真实密码"""
    data = request.get_json(silent=True) or {}
    tid = (data.get('template_id') or '').strip()
    model = (data.get('model') or '').strip()
    username = (data.get('username') or '').strip() or 'oxibackuser'
    if not re.match(r'^[A-Za-z0-9][A-Za-z0-9._-]{2,31}$', username):
        return jsonify({'ok': False, 'error': '备份账号 3-32 位，只能含字母数字点横线_下划线'}), 400
    tpl = next((t for t in BOOTSTRAP_TEMPLATES if t['id'] == tid), None)
    if not tpl:
        return jsonify({'ok': False, 'error': '模板不存在'}), 404
    cmds = [c.replace('oxibackuser', username) for c in tpl['create_commands']]
    valcmds = [c.replace('oxibackuser', username) for c in tpl['validation_commands']]
    manual = not cmds
    plan = {
        'template_id': tpl['id'], 'template_version': tpl['template_version'],
        'vendor': tpl['vendor'], 'platform': tpl['platform'], 'model': model or tpl['models'],
        'status': tpl['status'], 'risk_level': tpl['risk_level'],
        'default_username': username, 'username': username,
        'create_commands': cmds, 'validation_commands': valcmds,
        'readonly_note': tpl['readonly_note'].replace('oxibackuser', username),
        'rollback_note': tpl['rollback_note'].replace('oxibackuser', username),
        'test_status': tpl['test_status'],
        'manual_mode': manual,
        'requires_confirmation': True, 'execution': 'disabled',
    }
    audit('bootstrap_preview', tid, {'model': model, 'username': username, 'manual_mode': manual})
    return jsonify({'ok': True, 'plan': plan})


# ---- 操作审计查询 / 导出 ----
@app.route('/api/audit')
@require_auth
def api_audit():
    try:
        limit = max(1, min(int(request.args.get('limit', 200)), AUDIT_LIMIT))
    except (TypeError, ValueError):
        limit = 200
    rows = load_audit(limit, request.args.get('action', ''), request.args.get('q', ''))
    return jsonify({'ok': True, 'rows': rows, 'total': len(rows), 'actions': BOOTSTRAP_ACTIONS})


@app.route('/api/audit/export')
@require_admin
def api_audit_export():
    rows = load_audit(AUDIT_LIMIT)
    buf = io.StringIO()
    buf.write('\ufeff时间,操作人,角色,来源IP,动作,对象,结果,详情\n')
    for r in rows:
        vals = [r.get('ts', ''), r.get('operator', ''), r.get('role', ''), r.get('src_ip', ''),
                BOOTSTRAP_ACTIONS.get(r.get('action'), r.get('action', '')), r.get('target', ''),
                r.get('result', ''), json.dumps(r.get('detail', ''), ensure_ascii=False)]
        buf.write(','.join('"' + str(v).replace('"', '""') + '"' for v in vals) + '\n')
    audit('audit_export', 'audit.jsonl', {'rows': len(rows)})
    return Response(buf.getvalue(), content_type='text/csv; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="ncm-audit.csv"'})


# ---- 注册扩展模块：系统配置 / SQLite / 通知 / 监控 / AI / Zabbix ----
if ncm_ext is not None:
    ncm_ext.init(app, {
        'CONFIG_DIR': CONFIG_DIR, 'ARCHIVE_DIR': ARCHIVE_DIR,
        'OXIDIZED_URL': OXIDIZED_URL, 'VERSION': VERSION,
        'NAME_RE': NAME_RE, 'audit': audit, 'current_user': current_user,
        'require_auth': require_auth, 'require_admin': require_admin,
        'read_devices': read_devices, 'fetch_oxidized_status': fetch_oxidized_status,
        'system_health': system_health, 'git': git, 'git_versions': git_versions,
        'git_show': git_show, 'list_archive': list_archive, 'build_diff': build_diff,
        'lock': lock, 'IP_RE': IP_RE, 'MODELS': MODELS, 'GROUPS': GROUPS,
        'write_devices': write_devices, 'validate_device': validate_device,
        'load_groups': load_groups, 'load_device_groups': load_device_groups,
        'save_device_groups': save_device_groups, 'ensure_group_path': ensure_group_path,
        'trigger_reload': trigger_reload,
        'load_config': ncm_ext.load_config, 'save_config': ncm_ext.save_config,
        'db': ncm_ext.db, '_load_users': _load_users, '_save_users': _save_users,
        'generate_password_hash': generate_password_hash,
        'MONITOR_DIR': os.environ.get('NCM_MONITOR_DIR', '/opt/oxidized-backup/monitor'),
        'DOCS_DIR': os.environ.get('NCM_DOCS_DIR', '/opt/oxidized-backup/docs'),
        'NCM_ROOT': os.environ.get('NCM_ROOT', '/opt/oxidized-backup'),
    })
    print('[ncm_ext] 扩展模块已加载，版本', VERSION)

if ncm_ext2 is not None and ncm_ext is not None:
    ncm_ext2.init(app, {
        'CONFIG_DIR': CONFIG_DIR, 'ARCHIVE_DIR': ARCHIVE_DIR,
        'OXIDIZED_URL': OXIDIZED_URL, 'VERSION': VERSION,
        'NAME_RE': NAME_RE, 'IP_RE': IP_RE, 'MODELS': MODELS, 'GROUPS': GROUPS,
        'audit': audit, 'current_user': current_user,
        'require_auth': require_auth, 'require_admin': require_admin,
        'read_devices': read_devices, 'write_devices': write_devices,
        'validate_device': validate_device, 'trigger_reload': trigger_reload,
        'load_groups': load_groups, 'load_device_groups': load_device_groups,
        'save_device_groups': save_device_groups, 'ensure_group_path': ensure_group_path,
        'fetch_oxidized_status': fetch_oxidized_status,
        'git_versions': git_versions, 'git_show': git_show, 'list_archive': list_archive,
        'load_config': ncm_ext.load_config, 'save_config': ncm_ext.save_config,
        'db': ncm_ext.db, 'lock': lock,
        '_load_users': _load_users, '_save_users': _save_users,
        'generate_password_hash': generate_password_hash,
        'kv_json_get': ncm_ext3.kv_json_get if ncm_ext3 else None,
        'kv_json_set': ncm_ext3.kv_json_set if ncm_ext3 else None,
        'MONITOR_DIR': os.environ.get('NCM_MONITOR_DIR', '/opt/oxidized-backup/monitor'),
        'DOCS_DIR': os.environ.get('NCM_DOCS_DIR', '/opt/oxidized-backup/docs'),
        'NCM_ROOT': os.environ.get('NCM_ROOT', '/opt/oxidized-backup'),
    })

# ---- 注册 v1.2.0 扩展：统一存储 / LDAP 导入 / Zabbix 数据面 / AI 模型 / 备份恢复 / 克隆 ----
if ncm_ext3 is not None and ncm_ext is not None:
    ncm_ext3.init(app, {
        'CONFIG_DIR': CONFIG_DIR, 'ARCHIVE_DIR': ARCHIVE_DIR, 'VERSION': VERSION,
        'audit': audit, 'current_user': current_user,
        'require_auth': require_auth, 'require_admin': require_admin,
        'read_devices': read_devices, 'write_devices': write_devices,
        'validate_device': validate_device, 'trigger_reload': trigger_reload,
        'load_config': ncm_ext.load_config, 'save_config': ncm_ext.save_config,
        'db': ncm_ext.db, 'lock': lock,
        '_load_users': _load_users, '_save_users': _save_users,
        'generate_password_hash': generate_password_hash,
        'load_device_groups': load_device_groups, 'save_device_groups': save_device_groups,
        'ncm_ext': ncm_ext, 'ncm_ext2': ncm_ext2,
        'NCM_ROOT': os.environ.get('NCM_ROOT', '/opt/oxidized-backup'),
    })

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8080, debug=False, threaded=True)


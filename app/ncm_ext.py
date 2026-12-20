#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NCM 扩展模块：系统配置 / SQLite / 告警通知 / 备份监控 / Zabbix / AI 分析

设计原则：
  * 只依赖 Python 标准库（sqlite3 / urllib / smtplib / hashlib / hmac），不新增 pip 包
  * Git 仍是配置版本的唯一真相源；SQLite 只承接"会无限增长的结构化数据"
    （审计、告警、AI 结果、指标快照、去重状态），不重复存配置正文
  * 所有对外接口沿用主程序的 require_auth / require_admin
  * 任何后台任务异常都不许影响主业务
"""
import os
import io
import re
import csv
import json
import time
import gzip
import glob
import base64
import hashlib
import hmac
import sqlite3
import smtplib
import threading
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.header import Header
from functools import wraps

from flask import request, jsonify, Response

C = {}          # 主程序注入的上下文（路径、已有函数）
DB_FILE = None
CONFIG_FILE = None
_started = False
_alock = threading.Lock()

# ---------------- 系统配置 ----------------
DEFAULT_CONFIG = {
    'version': 1,
    'archive': {
        'keep_count': 6,          # current + v1..vN，总共保留几份（1~50）
        'keep_days': 0,           # 0=不限天数；>0 时删除 mtime 超期的 .cfg.gz
        'cleanup_on_hook': True,  # 归档钩子每次 post_store 顺带清理
        'cleanup_interval': 3600, # 后台线程定时清理间隔（秒）
    },
    'monitor': {
        'enabled': True,
        'interval': 300,          # 轮询间隔（秒）
        'stale_hours': 48,        # 超过多少小时没有成功采集视为备份超期
        'dedup_minutes': 60,      # 同一事件同一对象的告警抑制窗口
        'quiet_start': '',        # 免打扰开始 HH:MM，空=关闭
        'quiet_end': '',
    },
    'notify': {
        'enabled': False,
        'events': ['collect_failed', 'collect_recovered', 'config_changed',
                   'oxidized_down', 'backup_stale'],
        'channels': {
            'email': {'enabled': False, 'host': '', 'port': 465, 'ssl': True,
                      'username': '', 'password': '', 'from': '', 'to': ''},
            'feishu': {'enabled': False, 'webhook': '', 'secret': ''},
            'wecom': {'enabled': False, 'webhook': '', 'mentioned_list': ''},
            'dingtalk': {'enabled': False, 'webhook': '', 'secret': ''},
            'webhook': {'enabled': False, 'url': '', 'token': ''},
        },
    },
    'ai': {
        'enabled': False,          # 只用内置规则引擎（离线可用）
        'auto_analyze': False,     # 检测到配置变更后自动跑一次分析
        'endpoint': '',            # OpenAI 兼容地址，如 https://xx/v1
        'api_key': '',
        'model': 'gpt-4o-mini',
        'models': [],              # v1.2.0：从 /models 自动加载并勾选添加的模型
        'max_chars': 12000,
        'timeout': 60,
    },
    'zabbix': {
        'enabled': True,
        'http_data': True,        # v1.2.0：由平台直接对外提供 HTTP agent 数据
        'token': '',               # /api/monitor/* 的只读令牌
        'allow_loopback': True,    # 127.0.0.1 免令牌（zabbix_get 本机调用）
        'api_url': 'http://host.docker.internal/api_jsonrpc.php',
        'api_user': 'Admin', 'api_password': 'zabbix',
    },
    'retention': {
        'audit_days': 365,
        'alert_days': 180,
        'metrics_keep': 2000,
    },
    # ===== v1.1.0 新增配置段 =====
    'import': {
        'default_model': 'comware',
        'default_group': 'switch',
        'check_oxidized': True,     # 导入检查时校验 Oxidized REST 是否在线
        'probe_port': 22,           # 可选的备份可用性 TCP 探测端口
    },
    'ldap': {
        'enabled': False, 'host': '', 'port': 389,
        'use_ssl': False, 'start_tls': False, 'verify_cert': False,
        'bind_dn': '', 'bind_password': '', 'base_dn': '',
        'user_filter': '(sAMAccountName={username})',
        'user_dn_template': '',
        'attr_username': 'sAMAccountName', 'attr_display': 'displayName',
        'attr_group': 'memberOf',
        'default_role': 'user', 'auto_create': True, 'timeout': 8,
        'group_role_map': {},         # AD 组 DN -> NCM 角色
    },
    'syslog': {
        'enabled': False, 'host': '', 'port': 514, 'protocol': 'udp',
        'facility': 'local0', 'format': 'rfc5424', 'tag': 'ncm',
        'local_store': True, 'include_audit': True, 'include_fields': False,
        'events': ['all'],
    },
    'ftp': {
        'enabled': False, 'host': '', 'port': 21, 'username': '', 'password': '',
        'remote_dir': 'ncm-backup', 'passive': True, 'tls': False,
        'interval': 3600, 'skip_existing': True, 'timeout': 10,
        'backup_db': True,        # v1.2.0：连 ncm.db 一致性快照一起异地备份
    },
    'bootstrap': {
        'backup_username': 'oxibackuser',   # 初始化向导默认备份账号
    },
}

SECRET_KEYS = {'password', 'bind_password', 'api_password', 'secret', 'api_key', 'token', 'webhook', 'key'}
EVENT_NAMES = {
    'collect_failed': '设备采集失败', 'collect_recovered': '设备采集恢复',
    'config_changed': '配置发生变更', 'oxidized_down': 'Oxidized 服务不可达',
    'backup_stale': '备份超期未完成', 'notify_test': '通知测试',
}


def _deep_merge(base, patch):
    out = dict(base)
    for k, v in (patch or {}).items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    """系统配置主存 SQLite kv('json:system_config.json')；首次从文件迁移。
    同名 JSON 文件降级为冷备镜像，供 rotate_last5.rb / zabbix_ncm.py 等宿主机脚本读取。"""
    d = None
    try:
        con = db()
        try:
            row = con.execute("SELECT v FROM kv WHERE k='json:system_config.json'").fetchone()
            if row:
                d = json.loads(row['v'])
        finally:
            con.close()
    except Exception:
        pass
    if not isinstance(d, dict):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                d = json.load(f)
        except Exception:
            return json.loads(json.dumps(DEFAULT_CONFIG))
        if isinstance(d, dict):
            try:
                save_config(_deep_merge(DEFAULT_CONFIG, d))
            except Exception:
                pass
    return _deep_merge(DEFAULT_CONFIG, d)


def save_config(cfg):
    """写 SQLite 主存储 + 原子刷新冷备 JSON（600）"""
    try:
        con = db()
        try:
            con.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('json:system_config.json',?)",
                        (json.dumps(cfg, ensure_ascii=False),))
            con.commit()
        finally:
            con.close()
    except Exception:
        pass
    tmp = CONFIG_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp, 0o600)
    except Exception:
        pass
    os.replace(tmp, CONFIG_FILE)


def _mask(obj, path=''):
    if isinstance(obj, dict):
        return {k: (('***' if obj[k] else '') if k in SECRET_KEYS else _mask(v, path + '.' + k))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask(x, path) for x in obj]
    return obj


def _restore_secrets(patch, old):
    """把 '***' 还原成原值；只接受白名单内的键，避免前端塞入任意字段"""
    if isinstance(patch, dict) and isinstance(old, dict):
        for k, v in list(patch.items()):
            if k not in old:
                del patch[k]
                continue
            if k in SECRET_KEYS and v == '***':
                patch[k] = old[k]
            elif isinstance(v, dict) and isinstance(old[k], dict):
                _restore_secrets(v, old[k])
    return patch


def _validate(cfg):
    errs = []
    a = cfg.get('archive', {})
    for k, lo, hi in [('keep_count', 1, 50), ('keep_days', 0, 3650), ('cleanup_interval', 60, 86400)]:
        try:
            v = int(a.get(k))
            if not lo <= v <= hi:
                raise ValueError
            a[k] = v
        except Exception:
            errs.append('archive.%s 必须是 %d~%d 的整数' % (k, lo, hi))
    m = cfg.get('monitor', {})
    for k, lo, hi in [('interval', 30, 86400), ('stale_hours', 1, 8760), ('dedup_minutes', 0, 10080)]:
        try:
            v = int(m.get(k))
            if not lo <= v <= hi:
                raise ValueError
            m[k] = v
        except Exception:
            errs.append('monitor.%s 必须是 %d~%d 的整数' % (k, lo, hi))
    for k in ('quiet_start', 'quiet_end'):
        if m.get(k) and not re.match(r'^\d{2}:\d{2}$', str(m[k])):
            errs.append('monitor.%s 需为 HH:MM' % k)
    ev = cfg.get('notify', {}).get('events', [])
    if not isinstance(ev, list) or any(x not in EVENT_NAMES for x in ev):
        errs.append('notify.events 含未知事件')
    ai = cfg.get('ai', {})
    for k, lo, hi in [('max_chars', 1000, 100000), ('timeout', 5, 600)]:
        try:
            v = int(ai.get(k))
            if not lo <= v <= hi:
                raise ValueError
            ai[k] = v
        except Exception:
            errs.append('ai.%s 取值不合法' % k)
    r = cfg.get('retention', {})
    for k in ('audit_days', 'alert_days', 'metrics_keep'):
        try:
            r[k] = max(1, int(r.get(k)))
        except Exception:
            errs.append('retention.%s 必须是整数' % k)
    return errs

# ---------------- SQLite ----------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, operator TEXT, role TEXT,
  src_ip TEXT, action TEXT, target TEXT, result TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_audit_ts ON audit(ts);
CREATE INDEX IF NOT EXISTS ix_audit_action ON audit(action);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, event TEXT,
  target TEXT, title TEXT, message TEXT, sent INTEGER, channels TEXT);
CREATE INDEX IF NOT EXISTS ix_alerts_ts ON alerts(ts);
CREATE TABLE IF NOT EXISTS ai_analysis(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, name TEXT, sha TEXT, mode TEXT,
  engine TEXT, risk TEXT, summary TEXT, findings TEXT, recommendations TEXT,
  payload TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ai ON ai_analysis(name, sha, mode);
CREATE TABLE IF NOT EXISTS metrics(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS users(
  username TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user', source TEXT NOT NULL DEFAULT 'local',
  display TEXT DEFAULT '', permissions TEXT DEFAULT '', enabled INTEGER DEFAULT 1,
  created_at TEXT, updated_at TEXT);
"""


def db():
    con = sqlite3.connect(DB_FILE, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=NORMAL')
    return con


def db_init():
    con = db()
    try:
        con.executescript(SCHEMA)
        cols = [r[1] for r in con.execute('PRAGMA table_info(ai_analysis)').fetchall()]
        if 'payload' not in cols:
            con.execute('ALTER TABLE ai_analysis ADD COLUMN payload TEXT')
        # 旧格式缓存缺完整报告体，删掉后按需重新生成
        con.execute('DELETE FROM ai_analysis WHERE payload IS NULL')
        con.commit()
    finally:
        con.close()
    _migrate_audit_jsonl()


def _migrate_audit_jsonl():
    """把历史 audit.jsonl 一次性导入 SQLite；文件本身保留作为冷备，不再追加"""
    p = os.path.join(C['CONFIG_DIR'], 'audit.jsonl')
    con = db()
    try:
        row = con.execute("SELECT v FROM kv WHERE k='audit_migrated'").fetchone()
        if row:
            return
        n = 0
        if os.path.isfile(p):
            with open(p, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    _insert_audit(con, r)
                    n += 1
        con.execute("INSERT OR REPLACE INTO kv(k,v) VALUES('audit_migrated',?)",
                    (json.dumps({'rows': n, 'ts': _now()}),))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()


def _insert_audit(con, r):
    d = r.get('detail', '')
    if not isinstance(d, str):
        d = json.dumps(d, ensure_ascii=False)
    con.execute('INSERT INTO audit(ts,operator,role,src_ip,action,target,result,detail) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (r.get('ts', ''), r.get('operator', '-'), r.get('role', '-'),
                 r.get('src_ip', '-'), str(r.get('action', '')), str(r.get('target', ''))[:120],
                 str(r.get('result', 'ok')), d))


def audit_write(rec):
    """供主程序 audit() 调用；SQLite 失败时退回 JSONL，绝不丢审计"""
    try:
        con = db()
        try:
            _insert_audit(con, rec)
            con.commit()
        finally:
            con.close()
        return True
    except Exception:
        try:
            with open(os.path.join(C['CONFIG_DIR'], 'audit.jsonl'), 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        except Exception:
            pass
        return False


def audit_query(limit=200, action='', q=''):
    try:
        limit = max(1, min(int(limit), 5000))
    except Exception:
        limit = 200
    sql, args = 'SELECT * FROM audit WHERE 1=1', []
    if action:
        sql += ' AND action=?'; args.append(action)
    if q:
        sql += ' AND (operator LIKE ? OR target LIKE ? OR action LIKE ? OR detail LIKE ?)'
        args += ['%' + q + '%'] * 4
    sql += ' ORDER BY id DESC LIMIT ?'; args.append(limit)
    con = db()
    try:
        rows = [dict(r) for r in con.execute(sql, args).fetchall()]
    except Exception:
        rows = []
    finally:
        con.close()
    out = []
    for r in rows:
        try:
            r['detail'] = json.loads(r['detail']) if r['detail'] and r['detail'][:1] in '[{' else r['detail']
        except Exception:
            pass
        out.append(r)
    return out


def audit_count():
    con = db()
    try:
        return con.execute('SELECT COUNT(*) FROM audit').fetchone()[0]
    except Exception:
        return 0
    finally:
        con.close()


def kv_get(k, default=None):
    con = db()
    try:
        r = con.execute('SELECT v FROM kv WHERE k=?', (k,)).fetchone()
        return json.loads(r[0]) if r else default
    except Exception:
        return default
    finally:
        con.close()


def kv_set(k, v):
    con = db()
    try:
        con.execute('INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)', (k, json.dumps(v, ensure_ascii=False)))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()


def db_stats():
    con = db()
    try:
        t = {}
        for x in ('audit', 'alerts', 'ai_analysis', 'metrics', 'users', 'kv'):
            t[x] = con.execute('SELECT COUNT(*) FROM %s' % x).fetchone()[0]
        try:
            size = os.path.getsize(DB_FILE)
        except Exception:
            size = 0
        return {'tables': t, 'size_bytes': size, 'path': DB_FILE,
                'engine': 'SQLite ' + sqlite3.sqlite_version,
                'wal': os.path.isfile(DB_FILE + '-wal')}
    finally:
        con.close()


def db_cleanup(cfg):
    r = cfg.get('retention', {})
    cut_a = (datetime.now() - timedelta(days=int(r.get('audit_days', 365)))).strftime('%Y-%m-%d %H:%M:%S')
    cut_l = (datetime.now() - timedelta(days=int(r.get('alert_days', 180)))).strftime('%Y-%m-%d %H:%M:%S')
    con = db()
    try:
        con.execute('DELETE FROM audit WHERE ts < ?', (cut_a,))
        con.execute('DELETE FROM alerts WHERE ts < ?', (cut_l,))
        keep = int(r.get('metrics_keep', 2000))
        con.execute('DELETE FROM metrics WHERE id NOT IN (SELECT id FROM metrics ORDER BY id DESC LIMIT ?)', (keep,))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

# ---------------- 归档保留策略 ----------------
def archive_cleanup(cfg=None):
    """按 keep_count / keep_days 清理归档；返回删除的文件数"""
    cfg = cfg or load_config()
    a = cfg.get('archive', {})
    keep_count = max(1, int(a.get('keep_count', 6)))
    keep_days = int(a.get('keep_days', 0))
    root = C['ARCHIVE_DIR']
    if not os.path.isdir(root):
        return 0
    cutoff = time.time() - keep_days * 86400 if keep_days > 0 else None
    removed, now = 0, time.time()
    for d in glob.glob(os.path.join(root, '*')):
        if not os.path.isdir(d):
            continue
        files = sorted(glob.glob(os.path.join(d, '*.cfg.gz')),
                       key=lambda p: os.path.getmtime(p), reverse=True)
        for i, p in enumerate(files):
            too_many = i >= keep_count
            too_old = bool(cutoff and os.path.getmtime(p) < cutoff)
            # current.cfg.gz 永远不删（它是最新快照），除非超过天数且已有更新文件
            is_current = os.path.basename(p) == 'current.cfg.gz'
            if (too_many or too_old) and not (is_current and i == 0 and not too_old):
                try:
                    os.remove(p); removed += 1
                except Exception:
                    pass
    return removed

# ---------------- 通知渠道 ----------------
def _http_json(url, payload, headers=None, timeout=10):
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=data,
                                 headers={'Content-Type': 'application/json', **(headers or {})},
                                 method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode('utf-8', 'replace')[:500]


def _sign(secret):
    ts = str(round(time.time() * 1000))
    s = hmac.new(secret.encode(), ('%s\n%s' % (ts, secret)).encode(), hashlib.sha256).digest()
    return ts, urllib.parse.quote_plus(base64.b64encode(s).decode())


def _channel_send(kind, ch, title, message, level):
    """返回 (成功?, 说明)；所有异常都转成失败说明，不抛给调用方"""
    try:
        if kind == 'email':
            if not ch.get('host') or not ch.get('to'):
                return False, 'SMTP 主机或收件人为空'
            msg = MIMEText(message, 'plain', 'utf-8')
            msg['Subject'] = Header(title, 'utf-8')
            msg['From'] = ch.get('from') or ch.get('username', 'ncm')
            msg['To'] = ch.get('to')
            port = int(ch.get('port') or 465)
            if ch.get('ssl', True):
                s = smtplib.SMTP_SSL(ch['host'], port, timeout=12)
            else:
                s = smtplib.SMTP(ch['host'], port, timeout=12)
                try:
                    s.starttls()
                except Exception:
                    pass
            if ch.get('username'):
                s.login(ch['username'], ch.get('password', ''))
            s.sendmail(msg['From'], [x.strip() for x in str(ch['to']).split(',') if x.strip()], msg.as_string())
            s.quit()
            return True, 'SMTP 已发送'
        if kind == 'feishu':
            if not ch.get('webhook'):
                return False, 'webhook 为空'
            payload = {'msg_type': 'interactive', 'card': {
                'header': {'title': {'tag': 'plain_text', 'content': title},
                           'template': 'red' if level in ('critical', 'high') else 'orange'},
                'elements': [{'tag': 'div', 'text': {'tag': 'lark_md', 'content': message}}]}}
            if ch.get('secret'):
                ts, sign = _sign(ch['secret'])
                payload['timestamp'], payload['sign'] = ts, sign
            code, body = _http_json(ch['webhook'], payload)
            return code == 200 and '"code":0' in body.replace(' ', ''), 'HTTP %s %s' % (code, body[:120])
        if kind == 'wecom':
            if not ch.get('webhook'):
                return False, 'webhook 为空'
            ml = [x.strip() for x in str(ch.get('mentioned_list', '')).split(',') if x.strip()]
            payload = {'msgtype': 'text', 'text': {'content': title + '\n' + message,
                                                   'mentioned_list': ml}}
            code, body = _http_json(ch['webhook'], payload)
            return code == 200 and '"errcode":0' in body.replace(' ', ''), 'HTTP %s %s' % (code, body[:120])
        if kind == 'dingtalk':
            if not ch.get('webhook'):
                return False, 'webhook 为空'
            url = ch['webhook']
            if ch.get('secret'):
                ts, sign = _sign(ch['secret'])
                url += ('&' if '?' in url else '?') + 'timestamp=%s&sign=%s' % (ts, sign)
            payload = {'msgtype': 'markdown', 'markdown': {'title': title, 'text': '### ' + title + '\n\n' + message}}
            code, body = _http_json(url, payload)
            return code == 200 and '"errcode":0' in body.replace(' ', ''), 'HTTP %s %s' % (code, body[:120])
        if kind == 'webhook':
            if not ch.get('url'):
                return False, 'url 为空'
            code, body = _http_json(ch['url'],
                                    {'title': title, 'message': message, 'level': level,
                                     'source': 'oxidized-manager', 'time': _now()},
                                    headers={'X-NCM-Token': ch.get('token', '')} if ch.get('token') else None)
            return 200 <= code < 300, 'HTTP %s %s' % (code, body[:120])
    except Exception as e:
        return False, '%s: %s' % (type(e).__name__, str(e)[:200])
    return False, '未知渠道'


def dispatch_notify(event, target, title, message, level='warning', force=False):
    cfg = load_config()
    n = cfg.get('notify', {})
    m = cfg.get('monitor', {})
    results, sent = [], 0
    if not force and (not n.get('enabled') or event not in n.get('events', [])):
        results.append({'channel': '-', 'ok': False, 'detail': '通知未启用或事件未订阅'})
    elif not force and not _quiet_ok(m):
        results.append({'channel': '-', 'ok': False, 'detail': '处于免打扰时段'})
    elif not force and _deduped(event, target, int(m.get('dedup_minutes', 60))):
        results.append({'channel': '-', 'ok': False, 'detail': '去重窗口内已告警'})
    else:
        for kind, ch in (n.get('channels') or {}).items():
            if not isinstance(ch, dict) or not ch.get('enabled'):
                continue
            ok, detail = _channel_send(kind, ch, title, message, level)
            results.append({'channel': kind, 'ok': ok, 'detail': detail})
            sent += 1 if ok else 0
        if not results:
            results.append({'channel': '-', 'ok': False, 'detail': '没有启用任何通知渠道，事件已记录但未投递'})
    con = db()
    try:
        con.execute('INSERT INTO alerts(ts,level,event,target,title,message,sent,channels) '
                    'VALUES(?,?,?,?,?,?,?,?)',
                    (_now(), level, event, str(target)[:120], title, message[:4000], sent,
                     json.dumps(results, ensure_ascii=False)))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()
    # Syslog 集中日志：告警无论是否投递成功都外发一条
    try:
        import ncm_ext2
        ncm_ext2.syslog_emit('ncm.alert.' + str(event),
                             'warning' if level in ('high', 'critical', 'warning') else 'info',
                             (title + ' ' + message)[:1000],
                             {'event': event, 'target': str(target)[:120], 'level': level})
    except Exception:
        pass
    return {'event': event, 'target': target, 'sent': sent, 'results': results}


def _quiet_ok(m):
    s, e = m.get('quiet_start') or '', m.get('quiet_end') or ''
    if not s or not e:
        return True
    cur = datetime.now().strftime('%H:%M')
    return not (s <= cur <= e) if s <= e else not (cur >= s or cur <= e)


def _deduped(event, target, minutes):
    if minutes <= 0:
        return False
    k = 'dedup:%s:%s' % (event, target)
    last = kv_get(k)
    if last and time.time() - float(last) < minutes * 60:
        return True
    kv_set(k, time.time())
    return False


# ---------------- 备份监控 ----------------
def _parse_ts(s):
    for f in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M:%S %z'):
        try:
            return datetime.strptime(str(s)[:19], f.replace(' %z', ''))
        except Exception:
            continue
    return None


def monitor_cycle():
    cfg = load_config()
    m = cfg.get('monitor', {})
    status = C['fetch_oxidized_status']()
    devices = C['read_devices']()
    health = C['system_health']()
    now = datetime.now()
    stale_h = int(m.get('stale_hours', 48))
    fired = []

    def fire(event, target, title, message, level='warning'):
        r = dispatch_notify(event, target, title, message, level)
        fired.append({'event': event, 'target': target, 'sent': r['sent']})

    if not health.get('components', {}).get('oxidized', {}).get('ok'):
        fire('oxidized_down', 'oxidized', 'Oxidized 采集服务不可达',
             '管理程序无法连接 %s 的 REST 接口，备份采集可能已中断。\n检查容器状态：docker compose -f /opt/oxidized-backup/app/docker-compose.yml ps'
             % C['OXIDIZED_URL'], 'critical')

    prev_bad = kv_get('bad_nodes', {}) or {}
    cur_bad = {}
    for d in devices:
        name = d['name']
        s = status.get(name, {})
        st = s.get('status', 'unknown')
        if st == 'bad':
            cur_bad[name] = True
            if name not in prev_bad:
                fire('collect_failed', name, '设备采集失败：' + name,
                     '设备 %s（%s，%s）最近一次采集失败。\nOxidized 原始状态：%s\n最近采集：%s'
                     % (name, d['ip'], d['model'], s.get('raw', 'unknown'), s.get('last') or '无'),
                     'high')
        last = _parse_ts(s.get('last'))
        if not last or (now - last).total_seconds() > stale_h * 3600:
            fire('backup_stale', name, '备份超期：' + name,
                 '设备 %s 超过 %d 小时没有成功采集记录（最近：%s）。'
                 % (name, stale_h, s.get('last') or '无'), 'warning')
    for name in prev_bad:
        if name not in cur_bad:
            fire('collect_recovered', name, '设备采集恢复：' + name,
                 '设备 %s 采集状态已恢复正常。' % name, 'info')
    kv_set('bad_nodes', cur_bad)

    # Git HEAD 变化 = 有设备配置发生变更
    rc, head = C['git']('rev-parse', 'HEAD')
    head = head.strip()
    old_head = kv_get('git_head', '')
    if rc == 0 and head and old_head and head != old_head:
        rc2, log = C['git']('log', '--format=%s', '-1')
        summary = (log.strip() or '配置变更')[:200]
        msg = 'Git 仓库检测到新提交 %s\n说明：%s\n可在「配置对比 / AI 分析」中查看差异。' % (head[:10], summary)
        if cfg.get('ai', {}).get('auto_analyze'):
            try:
                dname = next((x['name'] for x in devices), '')
                if dname:
                    a = analyze_config(dname, 'change')
                    msg += '\nAI 风险级别：%s\n%s' % (a.get('risk', 'unknown'), a.get('summary', '')[:400])
            except Exception:
                pass
        fire('config_changed', head[:10], '网络设备配置发生变更', msg, 'info')
    if rc == 0 and head:
        kv_set('git_head', head)

    removed = archive_cleanup(cfg) if cfg.get('archive', {}).get('cleanup_interval') else 0
    db_cleanup(cfg)
    snap = {'time': _now(), 'devices': len(devices), 'ok': health.get('collection', {}).get('ok', 0),
            'bad': health.get('collection', {}).get('bad', 0), 'fired': len(fired), 'archived_removed': removed}
    con = db()
    try:
        con.execute('INSERT INTO metrics(ts,payload) VALUES(?,?)',
                    (_now(), json.dumps(snap, ensure_ascii=False)))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()
    return snap


def _monitor_loop():
    while True:
        try:
            if load_config().get('monitor', {}).get('enabled'):
                monitor_cycle()
        except Exception:
            pass
        try:
            interval = int(load_config().get('monitor', {}).get('interval', 300))
        except Exception:
            interval = 300
        time.sleep(max(30, interval))

# ---------------- AI 分析 ----------------
# 规则引擎：离线可用，覆盖网络配置里最常见的高风险 / 合规问题
RULES = [
    (r'^\s*(no\s+)?shutdown\b', 'high', '接口状态变更', '接口被 shutdown / no shutdown，会直接改变业务连通性，核对是否在变更窗口内。'),
    (r'^\s*(undo|no)\s+(access-list|acl|traffic|ip\s+access-group|packet-filter)\b', 'high', '安全策略删除', 'ACL / 包过滤相关配置被删除，可能造成访问策略放宽。'),
    (r'^\s*(undo|no)\s+(ntp|logging|log|snmp-server|snmp-agent|info-center)\b', 'medium', '运维观测能力下降', 'NTP / 日志 / SNMP 配置被删除，会影响时间同步与故障追溯。'),
    (r'^\s*(undo|no)\s+(ssh|stelnet)\b', 'high', '管理通道变更', 'SSH 服务相关配置被删除，可能导致带外管理中断。'),
    (r'\b(telnet\s+server\s+enable|undo\s+telnet\s+server\s+disable|service\s+telnet)\b', 'high', '弱管理协议', '配置中出现 Telnet 服务，明文传输管理凭据，建议改用 SSH。'),
    (r'\b(ip\s+http\s+server|ip\s+http\s+enable|undo\s+ip\s+http\s+shutdown)\b', 'medium', 'HTTP 管理面', '开启了 HTTP 管理面，建议使用 HTTPS 并限制源地址。'),
    (r'\b(snmp-server\s+community\s+(public|private)|snmp-agent\s+community\s+(read|write)\s+(public|private))\b', 'high', '默认 SNMP 团体字', '使用了 public / private 默认团体字，存在信息泄露风险。'),
    (r'\b(password\s+(simple|cipher|irreversible-cipher)|secret\s+\d|enable\s+password|local-user\s+\S+\s+password)\b', 'medium', '凭据写入配置', '配置中出现本地账号 / 口令定义，确认备份文件的访问权限与脱敏策略。'),
    (r'\b(ip\s+route\s+0\.0\.0\.0|ip\s+route-static\s+0\.0\.0\.0|set\s+route\s+0\.0\.0\.0)\b', 'high', '默认路由变更', '默认路由发生变化，可能改变整网出向流量路径。'),
    (r'\b(undo\s+)?(port\s+trunk|switchport\s+(trunk|access)|port\s+access|vlan\s+)\b', 'medium', '二层/VLAN 变更', '接口 VLAN / trunk 配置变化，核对生成树与广播域影响。'),
    (r'\b(ospf|bgp|isis|rip|static-route|router\s+bgp|peer\s+\d)\b', 'high', '路由协议变更', '动态路由 / 邻居配置变化，可能引发路由震荡。'),
    (r'\b(aaa|authentication|authorization|radius|tacacs|hwtacacs)\b', 'medium', '认证授权变更', 'AAA / 认证授权相关配置变化，核对管理账号是否仍可登录。'),
    (r'\b(commit|save\s+force|write\s+memory|reboot|reload)\b', 'medium', '持久化/重启动作', '配置中出现保存或重启类命令，留意配置是否已落盘。'),
]
COMPLIANCE = [
    (r'\btelnet\s+server\s+enable\b', 'telnet', '未禁用 Telnet（明文管理通道）'),
    (r'\bsnmp-server\s+community\s+(public|private)\b', 'snmp', '使用默认 SNMP 团体字'),
    (r'(?m)^\s*ntp\s+(server|unicast-peer)\b', 'ntp', None),
    (r'(?m)^\s*(info-center\s+loghost|logging\s+host|logging\s+\d)\b', 'syslog', None),
    (r'(?m)^\s*(ssh\s+server\s+enable|stelnet\s+server\s+enable)\b', 'ssh', None),
]


def local_analysis(name, mode, old_text, new_text, diff_text):
    changed = [l for l in diff_text.splitlines()
               if l[:1] in '+-' and not l.startswith(('+++', '---'))]
    adds = [l for l in changed if l.startswith('+')]
    dels = [l for l in changed if l.startswith('-')]
    findings = []
    seen = set()
    for ln in changed:
        body = ln[1:].strip()
        if not body:
            continue
        for pat, sev, cat, advice in RULES:
            if re.search(pat, body, re.I):
                key = (cat, body[:120])
                if key in seen:
                    continue
                seen.add(key)
                findings.append({'severity': sev, 'category': cat, 'line': body[:200],
                                 'advice': advice, 'direction': '新增' if ln.startswith('+') else '删除'})
                break
    compliance = []
    text = new_text or old_text or ''
    for pat, key, bad_msg in COMPLIANCE:
        hit = bool(re.search(pat, text, re.I | re.M))
        if bad_msg and hit:
            compliance.append({'item': key, 'ok': False, 'detail': bad_msg})
        elif not bad_msg:
            compliance.append({'item': key, 'ok': hit,
                               'detail': '已配置' if hit else '未发现相关配置，建议核对'})
    high = sum(1 for f in findings if f['severity'] == 'high')
    med = sum(1 for f in findings if f['severity'] == 'medium')
    risk = 'high' if high else ('medium' if med else ('low' if changed else 'none'))
    if mode == 'config':
        summary = ('对 %s 的当前配置完成规则体检：共 %d 行，检出 %d 项高风险、%d 项中风险线索，'
                   '%d 项合规检查未通过。' % (name, text.count('\n'), high, med,
                                          sum(1 for c in compliance if not c['ok'])))
    else:
        summary = ('%s 本次变更新增 %d 行、删除 %d 行；规则引擎检出 %d 项高风险、%d 项中风险线索。'
                   % (name, len(adds), len(dels), high, med))
    recs = []
    if high:
        recs.append('存在高风险变更，建议结合变更单核对操作时间、操作人与回退方案。')
    if any(not c['ok'] for c in compliance):
        recs.append('完善基础合规项（NTP / 日志 / 禁用 Telnet / SNMP 团体字 / SSH）。')
    if len(changed) > 200:
        recs.append('本次变更行数较多，优先关注路由、安全策略与接口状态类改动。')
    recs.append('用「配置对比」逐段复核，并把本报告归档到变更记录。')
    return {'engine': 'local', 'risk': risk, 'summary': summary,
            'findings': findings[:60], 'findings_total': len(findings),
            'compliance': compliance, 'recommendations': recs,
            'stats': {'adds': len(adds), 'dels': len(dels), 'changed': len(changed),
                      'lines': text.count('\n')}}


def llm_analysis(cfg, name, mode, diff_text, config_text):
    ai = cfg.get('ai', {})
    ep = (ai.get('endpoint') or '').rstrip('/')
    key = ai.get('api_key') or ''
    if not ai.get('enabled') or not ep or not key:
        return None
    url = ep if ep.endswith('/chat/completions') else ep + '/chat/completions'
    material = diff_text if mode == 'change' else config_text
    limit = int(ai.get('max_chars', 12000))
    if not material.strip():
        material = config_text
    prompt = (
        '你是资深网络运维工程师，请分析下面这份网络设备配置%s，输出严格的 JSON（不要 markdown 代码块）：\n'
        '{"risk":"high|medium|low|none","summary":"120字以内中文结论",'
        '"findings":[{"severity":"high|medium|low","category":"类别","line":"对应配置行或描述","advice":"建议"}],'
        '"recommendations":["建议1","建议2"]}\n'
        '重点关注：接口 shutdown、ACL/安全策略、路由协议与默认路由、VLAN/trunk、AAA/SSH、'
        'NTP/日志/SNMP、明文口令与默认团体字。不要臆造配置里没有的内容。\n\n'
        '设备：%s\n--- 配置内容开始 ---\n%s\n--- 配置内容结束 ---'
        % ('变更 diff' if mode == 'change' else '全文', name, material[:limit]))
    payload = {'model': ai.get('model') or 'gpt-4o-mini', 'messages': [
        {'role': 'system', 'content': '你是严谨的网络配置审计助手，只输出 JSON。'},
        {'role': 'user', 'content': prompt}], 'temperature': 0.2}
    try:
        code, body = _http_json(url, payload,
                                headers={'Authorization': 'Bearer ' + key},
                                timeout=int(ai.get('timeout', 60)))
        if code != 200:
            return None
        txt = json.loads(body)['choices'][0]['message']['content'].strip()
        txt = re.sub(r'^```(?:json)?|```$', '', txt, flags=re.M).strip()
        d = json.loads(txt)
        if not isinstance(d, dict) or d.get('risk') not in ('high', 'medium', 'low', 'none'):
            return None
        return {'engine': 'llm', 'risk': d['risk'], 'summary': str(d.get('summary', ''))[:1000],
                'findings': (d.get('findings') or [])[:60],
                'recommendations': (d.get('recommendations') or [])[:20],
                'model': ai.get('model')}
    except Exception:
        return None


def analyze_config(name, mode='change', sha='', model=''):
    cfg = load_config()
    vers = C['git_versions'](name)
    if mode == 'change':
        if len(vers) < 2:
            return {'ok': False, 'error': '该设备 Git 历史不足两个版本，无法做变更分析；可改用「配置体检」模式'}
        new_sha, old_sha = vers[0]['sha'], vers[1]['sha']
        new_text = C['git_show'](new_sha, name)
        old_text = C['git_show'](old_sha, name)
        import difflib
        diff_text = '\n'.join(difflib.unified_diff(
            old_text.splitlines(), new_text.splitlines(),
            fromfile=old_sha[:10], tofile=new_sha[:10], lineterm='', n=2))
        key_sha = new_sha
    else:
        if not vers:
            return {'ok': False, 'error': '该设备还没有 Git 配置版本'}
        key_sha = sha or vers[0]['sha']
        new_text = C['git_show'](key_sha, name)
        old_text, diff_text = '', ''
    con = db()
    try:
        r = con.execute('SELECT * FROM ai_analysis WHERE name=? AND sha=? AND mode=?',
                        (name, key_sha, mode)).fetchone()
        if r and r['payload']:
            try:
                d = json.loads(r['payload'])
                d['cached'] = True
                d['ok'] = True
                return d
            except Exception:
                pass
        elif r:
            d = dict(r)
            d['findings'] = json.loads(d['findings'])
            d['recommendations'] = json.loads(d['recommendations'])
            d.pop('payload', None)
            d['cached'] = True
            d['ok'] = True
            return d
    except Exception:
        pass
    finally:
        con.close()

    base = local_analysis(name, mode, old_text, new_text, diff_text)
    if model:
        # 分析页选中的模型优先于系统配置里的默认主模型
        cfg = json.loads(json.dumps(cfg))
        cfg.setdefault('ai', {})['model'] = model
    extra = llm_analysis(cfg, name, mode, diff_text, new_text)
    result = dict(base)
    result['ok'] = True
    result['name'] = name
    result['mode'] = mode
    result['sha'] = key_sha
    result['ts'] = _now()
    result['stats']['diff_chars'] = len(diff_text)
    result['stats']['config_chars'] = len(new_text)
    if extra:
        result['engine'] = 'local+llm'
        result['risk'] = extra['risk']
        result['summary'] = extra['summary']
        result['recommendations'] = extra['recommendations'] or result['recommendations']
        lf = result['findings']
        result['findings'] = (extra['findings'] + lf)[:80]
        result['llm'] = {'model': extra.get('model'), 'summary': extra['summary']}
    else:
        result['llm'] = None
        result['degraded'] = bool(cfg.get('ai', {}).get('enabled'))
    result['compliance'] = base['compliance']
    con = db()
    try:
        con.execute('INSERT OR REPLACE INTO ai_analysis(ts,name,sha,mode,engine,risk,summary,findings,recommendations,payload) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (result['ts'], name, key_sha, mode, result['engine'], result['risk'],
                     result['summary'], json.dumps(result['findings'], ensure_ascii=False),
                     json.dumps(result['recommendations'], ensure_ascii=False),
                     json.dumps(result, ensure_ascii=False)))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()
    C['audit']('ai_analyze', name, {'mode': mode, 'engine': result['engine'], 'risk': result['risk']})
    return result


# ---------------- Zabbix 监控数据接口 ----------------
def _zabbix_auth():
    cfg = load_config()
    z = cfg.get('zabbix', {})
    if not z.get('enabled'):
        return False
    tok = z.get('token') or ''
    got = (request.args.get('token') or request.headers.get('X-NCM-Token') or '')
    if tok and hmac.compare_digest(str(got), str(tok)):
        return True
    # 宿主机通过 docker-proxy 访问 127.0.0.1:8080 时，容器内看到的源地址是网桥网关
    _LOCAL = ('127.0.0.1', '::1', '172.18.0.1', '172.17.0.1')
    if z.get('allow_loopback') and request.remote_addr in _LOCAL:
        return True
    return False


def metrics_payload():
    cfg = load_config()
    health = C['system_health']()
    status = C['fetch_oxidized_status']()
    devices = C['read_devices']()
    stale_h = int(cfg.get('monitor', {}).get('stale_hours', 48))
    now = datetime.now()
    nodes, stat, stale = [], {'ok': 0, 'bad': 0, 'unknown': 0}, 0
    for d in devices:
        s = status.get(d['name'], {})
        st = s.get('status', 'unknown')
        last = _parse_ts(s.get('last'))
        is_stale = bool(not last or (now - last).total_seconds() > stale_h * 3600)
        if is_stale:
            stale += 1
        num = {'ok': 1, 'bad': 2}.get(st, 0)
        stat[st if st in stat else 'unknown'] += 1
        nodes.append({'name': d['name'], 'ip': d['ip'], 'model': d['model'],
                      'group': d['group'], 'status': num, 'status_text': st,
                      'last': s.get('last', ''), 'raw': s.get('raw', ''), 'stale': is_stale})
    rc, head = C['git']('rev-parse', '--short', 'HEAD')
    con = db()
    try:
        a24 = con.execute("SELECT COUNT(*) FROM alerts WHERE ts >= ?",
                          ((now - timedelta(hours=24)).strftime('%Y-%m-%d %H:%M:%S'),)).fetchone()[0]
    except Exception:
        a24 = 0
    finally:
        con.close()
    arch = 0
    try:
        for d in devices:
            arch += len(C['list_archive'](d['name']))
    except Exception:
        pass
    return {'ok': True, 'time': _now(),
            'oxidized_up': 1 if health.get('components', {}).get('oxidized', {}).get('ok') else 0,
            'manager_up': 1, 'devices': len(devices), 'collection': stat, 'stale': stale,
            'archive_files': arch, 'git_head': head.strip() if rc == 0 else '',
            'alerts_24h': a24, 'nodes': nodes,
            'policy': {'stale_hours': stale_h, 'interval': cfg.get('monitor', {}).get('interval'),
                       'keep_count': cfg.get('archive', {}).get('keep_count'),
                       'keep_days': cfg.get('archive', {}).get('keep_days')}}


# ---------------- 路由注册 ----------------
def init(app, ctx):
    global C, DB_FILE, CONFIG_FILE, _started
    C = ctx
    CONFIG_FILE = os.path.join(C['CONFIG_DIR'], 'system_config.json')
    DB_FILE = os.path.join(C['CONFIG_DIR'], 'ncm.db')
    db_init()
    cfg = load_config()
    if not cfg.get('zabbix', {}).get('token') or not os.path.exists(CONFIG_FILE):
        # 首次部署 / 令牌为空时生成随机监控令牌并落库 + 刷新冷备
        cfg['zabbix']['token'] = hashlib.sha256(os.urandom(32)).hexdigest()[:24]
        save_config(cfg)
    try:
        os.chown(CONFIG_FILE, 30000, 30000)
    except Exception:
        pass

    def auth(fn):
        return C['require_auth'](fn)

    def admin(fn):
        return C['require_admin'](fn)

    @app.route('/api/system/config')
    @auth
    def _cfg_get():
        cfg = load_config()
        return jsonify({'ok': True, 'config': _mask(cfg),
                        'events': EVENT_NAMES, 'db': db_stats(),
                        'version': C.get('VERSION', '1.0.0'),
                        'secret_hint': '密钥显示为 ***；提交时原样回传 *** 表示不修改'})

    @app.route('/api/system/config', methods=['PUT'])
    @admin
    def _cfg_put():
        data = request.get_json(silent=True) or {}
        patch = data.get('config') if isinstance(data.get('config'), dict) else data
        old = load_config()
        patch = _restore_secrets(json.loads(json.dumps(patch)), old)
        new = _deep_merge(old, patch)
        errs = _validate(new)
        if errs:
            return jsonify({'ok': False, 'error': '；'.join(errs)}), 400
        new['version'] = int(old.get('version', 1)) + 1
        save_config(new)
        C['audit']('system_config_update', 'system_config.json',
                   {'version': new['version'], 'sections': list(patch.keys())})
        return jsonify({'ok': True, 'config': _mask(new), 'note': '配置已生效；后台监控线程会在下个周期采用新参数'})

    @app.route('/api/system/config/test-notify', methods=['POST'])
    @admin
    def _cfg_test():
        r = dispatch_notify('notify_test', 'manual', 'NCM 通知测试',
                            '这是一条来自 Oxidized 管理平台的测试通知。\n时间：' + _now() +
                            '\n若收到说明渠道配置正确。', 'info', force=True)
        C['audit']('notify_test', 'manual', r['results'])
        return jsonify({'ok': True, 'result': r})

    @app.route('/api/system/alerts')
    @auth
    def _alerts():
        try:
            limit = max(1, min(int(request.args.get('limit', 100)), 1000))
        except Exception:
            limit = 100
        con = db()
        try:
            rows = [dict(r) for r in con.execute(
                'SELECT * FROM alerts ORDER BY id DESC LIMIT ?', (limit,)).fetchall()]
        except Exception:
            rows = []
        finally:
            con.close()
        for r in rows:
            try:
                r['channels'] = json.loads(r['channels'])
            except Exception:
                pass
        return jsonify({'ok': True, 'rows': rows, 'events': EVENT_NAMES, 'total': len(rows)})

    @app.route('/api/system/db')
    @auth
    def _db():
        cfg = load_config()
        return jsonify({'ok': True, 'stats': db_stats(),
                        'storage': 'SQLite (主存储) + JSON 冷备镜像',
                        'retention': cfg.get('retention'), 'audit_jsonl':
                        os.path.isfile(os.path.join(C['CONFIG_DIR'], 'audit.jsonl'))})

    @app.route('/api/monitor/run', methods=['POST'])
    @admin
    def _monitor_run():
        snap = monitor_cycle()
        C['audit']('monitor_run', 'manual', snap)
        return jsonify({'ok': True, 'snapshot': snap})

    @app.route('/api/monitor/metrics')
    def _metrics():
        if not _zabbix_auth():
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        return jsonify(metrics_payload())

    @app.route('/api/monitor/discovery')
    def _discovery():
        if not _zabbix_auth():
            return jsonify({'ok': False, 'error': 'forbidden'}), 403
        p = metrics_payload()
        return jsonify({'data': [{'{#DEVNAME}': n['name'], '{#DEVIP}': n['ip'],
                                 '{#MODEL}': n['model'], '{#GROUP}': n['group'],
                                 '{#STATUS}': str(n['status'])} for n in p['nodes']]})

    @app.route('/api/monitor/device')
    def _device_status():
        if not _zabbix_auth():
            return Response('0', mimetype='text/plain')
        name = request.args.get('name', '')
        for n in metrics_payload()['nodes']:
            if n['name'] == name:
                return Response(str(n['status']), mimetype='text/plain')
        return Response('0', mimetype='text/plain')

    @app.route('/api/ai/analyze', methods=['POST'])
    @auth
    def _ai_analyze():
        data = request.get_json(silent=True) or {}
        name = (data.get('name') or '').strip()
        mode = (data.get('mode') or 'change')
        if mode not in ('change', 'config'):
            return jsonify({'ok': False, 'error': 'mode 只能是 change 或 config'}), 400
        if not name or not C['NAME_RE'].match(name):
            return jsonify({'ok': False, 'error': '设备名不合法'}), 400
        r = analyze_config(name, mode, (data.get('sha') or '').strip(), (data.get('model') or '').strip())
        if not r.get('ok'):
            return jsonify(r), 400
        return jsonify(r)

    @app.route('/api/ai/history')
    @auth
    def _ai_history():
        con = db()
        try:
            rows = [dict(r) for r in con.execute(
                'SELECT id,ts,name,sha,mode,engine,risk,summary FROM ai_analysis '
                'ORDER BY id DESC LIMIT 100').fetchall()]
        except Exception:
            rows = []
        finally:
            con.close()
        return jsonify({'ok': True, 'rows': rows})

    @app.route('/api/ai/report/<int:rid>')
    @auth
    def _ai_report(rid):
        con = db()
        try:
            r = con.execute('SELECT * FROM ai_analysis WHERE id=?', (rid,)).fetchone()
            if not r:
                return jsonify({'ok': False, 'error': '报告不存在'}), 404
            d = dict(r)
            if d.get('payload'):
                payload = json.loads(d['payload'])
                payload['ok'] = True
                return jsonify(payload)
            d['findings'] = json.loads(d['findings'])
            d['recommendations'] = json.loads(d['recommendations'])
            d.pop('payload', None)
            d['ok'] = True
            return jsonify(d)
        finally:
            con.close()

    @app.route('/api/archive/cleanup', methods=['POST'])
    @admin
    def _archive_cleanup():
        n = archive_cleanup()
        C['audit']('archive_cleanup', 'config-archive', {'removed': n})
        return jsonify({'ok': True, 'removed': n})

    if not _started:
        _started = True
        threading.Thread(target=_monitor_loop, daemon=True, name='ncm-monitor').start()
    return app

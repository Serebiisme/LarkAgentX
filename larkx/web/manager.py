"""web 进程里的账号运行时: 每个账号一个 Listener 任务 + 可选的一个扫码登录流程 + 一份内存日志。"""
import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from loguru import logger

from .. import accounts, memory, profile, tasks
from ..agent import get_backend
from ..agent.backend import BACKENDS
from ..auth import AuthExpired, LarkAuth
from ..client import LarkClient
from ..listener import Listener
from ..media import download as download_media, extract_resource_key, message_resource_url
from ..region import REGIONS, get_region
from ..storage import Storage
from .login import LoginFlow


_ID = re.compile(r'[A-Za-z0-9_-]{1,64}')
_IMG_KEY_RE = re.compile(r'imageKey=([^\s)]+)')
_STICKER_KEY_RE = re.compile(r'\bkey=([^\s)]+)')
_DIM_RE = re.compile(r'\((\d+)x(\d+)\)')
_MEDIA_MAX_BYTES = 20 * 1024 * 1024


def _sniff_image_mime(data: bytes, fallback: str = '') -> str:
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if len(data) >= 12 and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    if data.startswith(b'BM'):
        return 'image/bmp'
    ct = (fallback or '').split(';', 1)[0].strip().lower()
    if ct.startswith('image/'):
        return ct
    return 'application/octet-stream'


def _parse_media_meta(msg) -> dict:
    """从 Message 行提取图片/表情包下载 key 与宽高；非图片/表情包返回空 dict。"""
    import json as _json
    tname = (msg.msg_type_name or '').upper()
    mtype = int(msg.msg_type or 0)
    if tname == 'IMAGE' or mtype == 5:
        kind = 'image'
        mtype = 5
    elif tname == 'STICKER' or mtype == 10:
        kind = 'sticker'
        mtype = 10
    else:
        return {}
    data = {}
    if msg.content_data:
        try:
            parsed = _json.loads(msg.content_data)
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
    key = extract_resource_key(mtype, data)
    if not key:
        text = msg.content or ''
        m = _IMG_KEY_RE.search(text) if kind == 'image' else _STICKER_KEY_RE.search(text)
        key = m.group(1) if m else ''
    if not key:
        return {}
    width = height = 0
    if kind == 'image':
        v2 = data.get('imageV2') or {}
        for variant in v2.get('variants') or []:
            if variant.get('type') == 1:
                sz = variant.get('size') or {}
                width, height = int(sz.get('width') or 0), int(sz.get('height') or 0)
                break
        if not width:
            orig = (data.get('image') or {}).get('origin') or {}
            width, height = int(orig.get('width') or 0), int(orig.get('height') or 0)
        if not width:
            dm = _DIM_RE.search(msg.content or '')
            if dm:
                width, height = int(dm.group(1)), int(dm.group(2))
    else:
        width, height = int(data.get('width') or 0), int(data.get('height') or 0)
    return {'kind': kind, 'key': key, 'width': width, 'height': height}
_HHMM = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')
_WEEKDAY_NAMES = {1: '周一', 2: '周二', 3: '周三', 4: '周四', 5: '周五', 6: '周六', 7: '周日'}
DEFAULT_SCHEDULE = {
    'enabled': False,
    'start_time': '09:00',
    'stop_enabled': False,
    'stop_time': '19:00',
    'days': [1, 2, 3, 4, 5],
}


def _clean_days(days) -> list:
    if not isinstance(days, (list, tuple, set)):
        return list(DEFAULT_SCHEDULE['days'])
    out = sorted({int(d) for d in days if isinstance(d, int) and 1 <= d <= 7})
    return out


def _days_label(days: list) -> str:
    if days == [1, 2, 3, 4, 5, 6, 7]:
        return '每天'
    if days == [1, 2, 3, 4, 5]:
        return '工作日'
    if days == [6, 7]:
        return '周末'
    return '、'.join(_WEEKDAY_NAMES[d] for d in days if d in _WEEKDAY_NAMES) or '未选择'


def _next_trigger_label(hhmm: str, days: list, now: datetime = None) -> str:
    if not days or not _HHMM.match(hhmm or ''):
        return ''
    now = now or datetime.now()
    hour, minute = (int(x) for x in hhmm.split(':'))
    for offset in range(0, 8):
        cand_date = now.date() + timedelta(days=offset)
        if cand_date.isoweekday() not in days:
            continue
        cand_dt = datetime(cand_date.year, cand_date.month, cand_date.day, hour, minute)
        if cand_dt > now:
            if offset == 0:
                return f'今天 {hhmm}'
            if offset == 1:
                return f'明天 {hhmm}'
            return f'{_WEEKDAY_NAMES[cand_date.isoweekday()]} {hhmm}'
    return ''


def _normalize_schedule(raw: dict, now: datetime = None) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    enabled = bool(raw.get('enabled', False))
    start_time = str(raw.get('start_time') or DEFAULT_SCHEDULE['start_time']).strip()
    if not _HHMM.match(start_time):
        start_time = DEFAULT_SCHEDULE['start_time']
    stop_enabled = bool(raw.get('stop_enabled', False))
    stop_time = str(raw.get('stop_time') or DEFAULT_SCHEDULE['stop_time']).strip()
    if not _HHMM.match(stop_time):
        stop_time = DEFAULT_SCHEDULE['stop_time']
    days = _clean_days(raw.get('days')) if 'days' in raw else list(DEFAULT_SCHEDULE['days'])
    if not days:
        days = list(DEFAULT_SCHEDULE['days'])
    return {
        'enabled': enabled,
        'start_time': start_time,
        'stop_enabled': stop_enabled,
        'stop_time': stop_time,
        'days': days,
        'days_label': _days_label(days),
        'next_start': _next_trigger_label(start_time, days, now=now) if enabled else '',
        'next_stop': _next_trigger_label(stop_time, days, now=now) if (enabled and stop_enabled) else '',
    }


def _plain(text) -> str:
    """搜索结果里的高亮标记去掉,只留文字。"""
    return re.sub(r'<[^>]*>', '', str(text or '')).strip()


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class LogBuffer:
    """按账号分桶的环形日志。loguru sink 在任意线程调用,deque.append 是线程安全的。"""
    MAX = 400

    def __init__(self):
        self.buckets = {}
        self.seq = 0

    def sink(self, message):
        rec = message.record
        key = rec['extra'].get('account') or '_system'
        self.seq += 1
        self.buckets.setdefault(key, deque(maxlen=self.MAX)).append({
            'seq': self.seq,
            'time': rec['time'].strftime('%H:%M:%S'),
            'level': rec['level'].name,
            'text': rec['message'],
        })

    def get(self, account_id: str, since: int = 0) -> list:
        return [e for e in list(self.buckets.get(account_id, ())) if e['seq'] > since]

    def drop(self, account_id: str):
        self.buckets.pop(account_id, None)


class Manager:
    CLIENT_RETRY = 60       # 登录失效时,多久才再试着建一次客户端(头像请求是成批来的)
    AVATAR_RETRY = 600      # 取不到的头像多久才再试一次
    PROFILE_RETRY = 600

    def __init__(self):
        self.listeners = {}
        self.logins = {}
        self.storages = {}
        self.clients = {}
        self.logs = LogBuffer()
        self._client_lock = threading.Lock()
        self._client_fail = {}
        self._avatar_miss = {}
        self._profile_tried = {}
        self._runtime_cache = {}
        self._names = {}
        self._loop = None
        self._sched_task = None
        self._sched_fired = {}
        self._sink_id = logger.add(self.logs.sink, level='INFO', format='{message}')

    # ---------- 账号 ----------
    def require(self, account_id: str) -> str:
        try:
            account_id = accounts.normalize(account_id)
        except ValueError as e:
            raise NotFound(str(e))
        if not accounts.exists(account_id):
            raise NotFound(f'账号不存在: {account_id}')
        return account_id

    def storage(self, account_id: str) -> Storage:
        if account_id not in self.storages:
            self.storages[account_id] = Storage(account_id=account_id)
        return self.storages[account_id]

    def describe(self, account_id: str) -> dict:
        meta = accounts.read_meta(account_id)
        auth = LarkAuth(account_id)
        listener = self.listeners.get(account_id)
        login = self.logins.get(account_id)
        if listener is not None:
            state, error = listener.state, listener.error
        elif not auth.cookies:
            state, error = 'no_login', ''
        else:
            state, error = 'stopped', ''
        settings = accounts.get_settings(account_id)
        prof = meta.get('profile') or {}
        if auth.cookies:
            self._refresh_profile_soon(account_id, prof)
        return {
            'id': account_id,
            'name': accounts.display_name(account_id),
            'remark': meta.get('name') or '',
            'company': prof.get('company', ''),
            'avatar': f'/api/accounts/{account_id}/avatars/user/{auth.user_id}' if auth.user_id else '',
            'region': auth.region.name,
            'region_label': auth.region.label,
            'autostart': bool(meta.get('autostart')),
            'has_credentials': bool(auth.cookies),
            'user_id': auth.user_id,
            'saved_at': auth.saved_at,
            'state': state,
            'error': error,
            'backend': settings['agent_backend'],
            'memory': bool(settings['memory_enabled']),
            'queue': listener.stats() if listener else {'busy': 0, 'queued': 0},
            'login': login.snapshot() if login and not login.done else None,
            'schedule': self.get_schedule(account_id),
        }

    def list(self) -> list:
        return [self.describe(i) for i in accounts.list_ids() if not accounts.read_meta(i).get('pending')]

    def create(self, name: str, region: str, pending: bool = False) -> dict:
        get_region(region)
        account_id = accounts.create(name, region)
        if pending:
            accounts.update_meta(account_id, pending=True)
        return self.describe(account_id)

    def add_by_qr(self, region: str) -> dict:
        """添加账号 = 直接开始扫码。账号先以「待定」存在,登录成功才转正;取消就连同目录删掉。"""
        acc = self.create('', region, pending=True)
        return {'account_id': acc['id'], **self.start_login(acc['id'], region)}

    def cancel_add(self, account_id: str):
        account_id = self.require(account_id)
        self.cancel_login(account_id)
        if accounts.read_meta(account_id).get('pending'):
            self._drop_files(account_id)

    def purge_pending(self):
        for account_id in accounts.list_ids():
            if accounts.read_meta(account_id).get('pending'):
                accounts.delete(account_id)

    def _on_login_success(self, flow: LoginFlow):
        """扫码成功(在登录线程里)。同一个人再次扫码不新增账号,否则两条连接会把同一条消息回复两次。"""
        account_id = flow.account_id
        auth = LarkAuth(account_id)
        same = next((a for a in accounts.list_ids() if a != account_id and LarkAuth(a).user_id == auth.user_id
                     and auth.user_id and not accounts.read_meta(a).get('pending')), None)
        if same and accounts.read_meta(account_id).get('pending'):
            shutil.copyfile(auth.path, LarkAuth(same).path)
            self._drop_files(account_id)
            flow.account_id = account_id = same
        else:
            accounts.update_meta(account_id, pending=False)
        self._after_login(account_id)
        self.refresh_profile(account_id, force=True)

    def _after_login(self, account_id: str):
        """新凭证生效: 清掉基于旧凭证的一切。否则账号会一直停在「需要重新登录」,头像也要等重试时间过了才取。
        账号是因为登录失效才停下的,就自动重新启动。"""
        listener = self.listeners.get(account_id)
        resume = bool(listener and listener.state == 'login_required')
        if listener and not listener.active:
            self.listeners.pop(account_id, None)
        client = self.clients.pop(account_id, None)
        if client:
            client.close()
        self._client_fail.pop(account_id, None)
        self._profile_tried.pop(account_id, None)
        for key in [k for k in self._avatar_miss if k[0] == account_id]:
            self._avatar_miss.pop(key, None)
        if resume and self._loop:
            asyncio.run_coroutine_threadsafe(self._resume(account_id), self._loop)

    async def _resume(self, account_id: str):
        # 扫码登录时,登录流程要等账号资料取完才算结束,结束前不能启动
        for _ in range(300):
            flow = self.logins.get(account_id)
            if not flow or flow.done:
                break
            await asyncio.sleep(0.1)
        log = logger.bind(account=account_id)
        try:
            await self.start(account_id)
            log.info('重新登录成功，已自动恢复运行')
        except Exception as e:
            log.warning(f'重新登录后没能自动启动: {e}')

    def _drop_files(self, account_id: str):
        st = self.storages.pop(account_id, None)
        if st:
            st.close()
        self.clients.pop(account_id, None)
        accounts.delete(account_id)
        self.logs.drop(account_id)

    async def delete(self, account_id: str):
        account_id = self.require(account_id)
        await self.stop(account_id)
        self.cancel_login(account_id)
        self._drop_files(account_id)

    # ---------- 设置 ----------
    def get_settings(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        cfg = accounts.get_settings(account_id)
        meta = accounts.read_meta(account_id)
        muted_ids = [str(c) for c in (cfg.get('muted_chats') or []) if str(c).strip()]
        st = self.storage(account_id)
        chat_names = {str(c.chat_id): c.name for c in st.list_chats(limit=1000) if c.name}
        saved_names = meta.get('muted_chat_names') or {}
        aliases = {str(k): str(v).strip() for k, v in (meta.get('chat_aliases') or {}).items() if str(v).strip()}
        muted_items = [
            {'chat_id': cid, 'name': aliases.get(cid) or chat_names.get(cid) or saved_names.get(cid) or cid}
            for cid in muted_ids
        ]
        return {
            'remark': meta.get('name') or '',
            'autostart': bool(meta.get('autostart')),
            'agent_backend': cfg['agent_backend'],
            'agent_model': cfg['agent_model'],
            'workdir': cfg['workdir'],
            'agent_timeout': cfg['agent_timeout'],
            'system_prompt': cfg['system_prompt'],
            'context_scope': cfg['context_scope'],
            'mark_read': bool(cfg['mark_read']),
            'reply_in_topic': bool(cfg['reply_in_topic']),
            'reply_mode': cfg['reply_mode'],
            'reply_signature': cfg['reply_signature'],
            'ack_reaction': bool(cfg['ack_reaction']),
            'deny_reply': cfg['deny_reply'],
            'memory_enabled': bool(cfg['memory_enabled']),
            'memory_review_at': cfg['memory_review_at'],
            'muted_chats': muted_ids,
            'muted_chat_items': muted_items,
            'triggers': cfg['triggers'],
        }

    def save_settings(self, account_id: str, data: dict) -> dict:
        account_id = self.require(account_id)
        workdir = data['workdir'].strip()
        if workdir and not os.path.isdir(workdir):
            raise ValueError(f'工作目录不存在: {workdir}')
        data = {**data, 'workdir': workdir}
        accounts.update_meta(account_id, name=data['remark'].strip(), autostart=data['autostart'])
        accounts.save_settings(account_id, data)
        return {'applied': self._apply_running(account_id)}

    def get_schedule(self, account_id: str, now: datetime = None) -> dict:
        account_id = self.require(account_id)
        meta = accounts.read_meta(account_id)
        return _normalize_schedule(meta.get('schedule'), now=now)

    def save_schedule(self, account_id: str, data: dict) -> dict:
        """保存账号定时开启（及可选定时停止）计划。"""
        account_id = self.require(account_id)
        enabled = bool(data.get('enabled', False))
        start_time = str(data.get('start_time') or DEFAULT_SCHEDULE['start_time']).strip()
        stop_enabled = bool(data.get('stop_enabled', False))
        stop_time = str(data.get('stop_time') or DEFAULT_SCHEDULE['stop_time']).strip()
        days = _clean_days(data.get('days'))
        if not _HHMM.match(start_time):
            raise ValueError('开启时间格式无效，请使用 HH:MM')
        if not _HHMM.match(stop_time):
            raise ValueError('停止时间格式无效，请使用 HH:MM')
        if enabled and not days:
            raise ValueError('请至少选择一个重复日期')
        if enabled and stop_enabled and start_time == stop_time:
            raise ValueError('定时开启和定时停止时间不能相同')
        stored = {
            'enabled': enabled,
            'start_time': start_time,
            'stop_enabled': stop_enabled,
            'stop_time': stop_time,
            'days': days or list(DEFAULT_SCHEDULE['days']),
        }
        accounts.update_meta(account_id, schedule=stored)
        self._sched_fired.pop((account_id, 'start'), None)
        self._sched_fired.pop((account_id, 'stop'), None)
        return self.get_schedule(account_id)

    def _apply_running(self, account_id: str) -> bool:
        """保存即生效:把新配置热更新进运行中的监听,不用重启(重启会丢掉排队中的消息)。"""
        listener = self.listeners.get(account_id)
        if listener and listener.active:
            listener.apply_settings(accounts.get_settings(account_id))
            return True
        return False

    def set_chat_agent(self, account_id: str, chat_id: str, enabled: bool) -> dict:
        """按会话开关 agent。默认全部关闭（仅白名单 include_chats 开启），打开单会话只加该会话进白名单。"""
        account_id = self.require(account_id)
        chat_id = str(chat_id)
        meta = accounts.read_meta(account_id)
        settings = dict(meta.get('settings') or {})
        triggers = {**accounts.get_settings(account_id)['triggers'], **(settings.get('triggers') or {})}
        allow_all = bool(triggers.get('allow_all_chats', False))
        exclude = [str(c) for c in (triggers.get('exclude_chats') or []) if str(c) != chat_id]
        include = [str(c) for c in (triggers.get('include_chats') or []) if str(c) != chat_id]
        if enabled:
            if not allow_all:
                include.append(chat_id)
        else:
            if allow_all:
                exclude.append(chat_id)
        settings['triggers'] = {**triggers, 'allow_all_chats': allow_all, 'exclude_chats': exclude, 'include_chats': include}
        accounts.update_meta(account_id, settings=settings)
        self._apply_running(account_id)
        return {'agent_enabled': enabled}

    def set_chat_mute(self, account_id: str, chat_id: str, muted: bool) -> dict:
        """按会话开启/关闭消息免打扰（屏蔽消息接收与展示，需在设置中重新开启恢复）。"""
        account_id = self.require(account_id)
        chat_id = str(chat_id)
        meta = accounts.read_meta(account_id)
        settings = dict(meta.get('settings') or {})
        current = [str(c) for c in (accounts.get_settings(account_id).get('muted_chats') or []) if str(c).strip()]
        muted_list = [c for c in current if c != chat_id]
        saved_names = dict(meta.get('muted_chat_names') or {})
        unread_list = [str(c) for c in (meta.get('unread_chats') or []) if str(c).strip()]
        if muted:
            muted_list.append(chat_id)
            unread_list = [c for c in unread_list if c != chat_id]
            for c in self.storage(account_id).list_chats(limit=1000):
                if str(c.chat_id) == chat_id and c.name:
                    saved_names[chat_id] = c.name
                    break
        else:
            saved_names.pop(chat_id, None)
        settings['muted_chats'] = muted_list
        accounts.update_meta(
            account_id,
            settings=settings,
            muted_chat_names=saved_names,
            unread_chats=unread_list,
        )
        self._apply_running(account_id)
        return {'muted': muted, 'muted_chats': muted_list}

    def set_chat_unread(self, account_id: str, chat_id: str, unread: bool) -> dict:
        """手动标记或取消会话未读状态。"""
        account_id = self.require(account_id)
        chat_id = str(chat_id)
        meta = accounts.read_meta(account_id)
        current = [str(c) for c in (meta.get('unread_chats') or []) if str(c).strip()]
        unread_list = [c for c in current if c != chat_id]
        if unread:
            unread_list.append(chat_id)
        accounts.update_meta(account_id, unread_chats=unread_list)
        return {'unread': unread}

    def set_chat_alias(self, account_id: str, chat_id: str, alias: str) -> dict:
        """设置或清空会话本地自定义别名（留空则恢复原始会话名）。"""
        account_id = self.require(account_id)
        chat_id = str(chat_id)
        clean = (alias or '').strip()
        meta = accounts.read_meta(account_id)
        aliases = {str(k): str(v).strip() for k, v in (meta.get('chat_aliases') or {}).items() if str(v).strip()}
        if clean:
            aliases[chat_id] = clean
        else:
            aliases.pop(chat_id, None)
        accounts.update_meta(account_id, chat_aliases=aliases)
        raw_name = ''
        for c in self.storage(account_id).list_chats(limit=1000):
            if str(c.chat_id) == chat_id and c.name:
                raw_name = c.name
                break
        return {'chat_id': chat_id, 'alias': clean, 'raw_name': raw_name, 'name': clean or raw_name or chat_id}

    def _session_key(self, cfg: dict, chat_id: str, anchor: str) -> str:
        scope = cfg['context_scope']
        if scope == 'global':
            return 'global'
        return str(chat_id) if scope == 'chat' else f'{chat_id}:{anchor or ""}'

    def reset_session(self, account_id: str, chat_id: str, anchor: str = '') -> dict:
        """和在飞书里发 /clear 一样: 清排队 + 换新 agent 会话。"""
        account_id = self.require(account_id)
        listener = self.listeners.get(account_id)
        cfg = listener.cfg if listener else accounts.get_settings(account_id)
        key = self._session_key(cfg, chat_id, anchor)
        if listener and listener.dispatcher:
            return {'cleared': listener.dispatcher.clear_session(key)}
        get_backend(storage=self.storage(account_id), cfg=cfg, account_id=account_id).reset_session(key)
        return {'cleared': 0}

    # ---------- 运行 ----------
    async def start(self, account_id: str) -> dict:
        self._loop = asyncio.get_running_loop()
        account_id = self.require(account_id)
        existing = self.listeners.get(account_id)
        if existing and existing.active:
            raise Conflict('账号已在运行')
        login = self.logins.get(account_id)
        if login and not login.done:
            raise Conflict('正在扫码登录，请先完成或取消')
        if not LarkAuth(account_id).cookies:
            raise Conflict('还没有登录凭证，请先登录')
        listener = Listener(account_id, agent=True)
        self.listeners[account_id] = listener
        listener.task = asyncio.create_task(self._supervise(listener))
        return self.describe(account_id)

    async def _supervise(self, listener: Listener):
        try:
            await listener.run()
        except asyncio.CancelledError:
            pass
        except Exception:
            # Listener.run 已记录状态和日志,这里只防止「Task exception never retrieved」
            pass

    async def stop(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        listener = self.listeners.get(account_id)
        if listener and listener.task and not listener.task.done():
            listener.task.cancel()
            await asyncio.gather(listener.task, return_exceptions=True)
        self.listeners.pop(account_id, None)
        return self.describe(account_id)

    async def restart(self, account_id: str) -> dict:
        await self.stop(account_id)
        return await self.start(account_id)

    async def autostart_all(self):
        self.purge_pending()
        for account_id in accounts.list_ids():
            if accounts.read_meta(account_id).get('autostart') and LarkAuth(account_id).cookies:
                try:
                    await self.start(account_id)
                except Exception as e:
                    logger.bind(account=account_id).error(f'自启失败: {e}')

    def start_scheduler(self):
        if self._sched_task and not self._sched_task.done():
            return
        self._sched_task = asyncio.create_task(self._scheduler_loop())

    async def _scheduler_loop(self):
        while True:
            try:
                await self._check_schedules()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f'定时开启调度检查异常: {e}')
            await asyncio.sleep(10)

    async def _check_schedules(self, now: datetime = None):
        now = now or datetime.now()
        weekday = now.isoweekday()
        hhmm = now.strftime('%H:%M')
        slot = now.strftime('%Y-%m-%d %H:%M')
        for account_id in accounts.list_ids():
            meta = accounts.read_meta(account_id)
            if meta.get('pending'):
                continue
            sched = _normalize_schedule(meta.get('schedule'), now=now)
            if not sched['enabled'] or weekday not in sched['days']:
                continue
            listener = self.listeners.get(account_id)
            running = bool(listener and listener.active)
            login = self.logins.get(account_id)
            logging_in = bool(login and not login.done)
            if hhmm == sched['start_time'] and self._sched_fired.get((account_id, 'start')) != slot:
                self._sched_fired[(account_id, 'start')] = slot
                if not running and not logging_in and LarkAuth(account_id).cookies:
                    try:
                        await self.start(account_id)
                        logger.bind(account=account_id).info(f'定时开启：已按计划（{hhmm}）自动启动账号')
                    except Exception as e:
                        logger.bind(account=account_id).warning(f'定时开启失败: {e}')
            if (
                sched['stop_enabled']
                and sched['stop_time'] != sched['start_time']
                and hhmm == sched['stop_time']
                and self._sched_fired.get((account_id, 'stop')) != slot
            ):
                self._sched_fired[(account_id, 'stop')] = slot
                if running:
                    try:
                        await self.stop(account_id)
                        logger.bind(account=account_id).info(f'定时停止：已按计划（{hhmm}）自动停止账号')
                    except Exception as e:
                        logger.bind(account=account_id).warning(f'定时停止失败: {e}')

    async def shutdown(self):
        if self._sched_task and not self._sched_task.done():
            self._sched_task.cancel()
            await asyncio.gather(self._sched_task, return_exceptions=True)
        self._sched_task = None
        for account_id in list(self.listeners):
            await self.stop(account_id)
        for account_id in list(self.logins):
            self.cancel_login(account_id)
        for st in self.storages.values():
            st.close()
        for client in self.clients.values():
            client.close()
        logger.remove(self._sink_id)

    # ---------- 登录 ----------
    def _ensure_not_running(self, account_id: str):
        listener = self.listeners.get(account_id)
        if listener and listener.active:
            raise Conflict('账号正在运行，请先停止再重新登录')

    def start_login(self, account_id: str, region: str = None) -> dict:
        account_id = self.require(account_id)
        self._ensure_not_running(account_id)
        self.cancel_login(account_id)
        region = region or LarkAuth(account_id).region.name
        flow = LoginFlow(account_id, region, on_success=self._on_login_success)
        self.logins[account_id] = flow
        return flow.snapshot()

    def login_status(self, account_id: str) -> dict:
        flow = self.logins.get(accounts.normalize(account_id))
        if flow:
            return flow.snapshot()
        self.require(account_id)
        return {'state': 'idle', 'message': '', 'qr': '', 'attempt': 0, 'account_id': account_id}

    def cancel_login(self, account_id: str):
        flow = self.logins.pop(account_id, None)
        if flow:
            flow.cancel()

    def cookie_login(self, account_id: str, cookie: str, region: str = None) -> str:
        account_id = self.require(account_id)
        self._ensure_not_running(account_id)
        self.cancel_login(account_id)
        auth = LarkAuth(account_id)
        msg = auth.import_cookie_string(cookie, get_region(region) if region else auth.region)
        accounts.update_meta(account_id, pending=False)
        self._after_login(account_id)
        threading.Thread(target=self.refresh_profile, args=(account_id, True), daemon=True).start()
        return msg

    # ---------- 飞书客户端 ----------
    def api_client(self, account_id: str) -> LarkClient:
        """网页操作用的客户端: 账号在运行就用它的,否则建一个并缓存。有网络请求,在线程里调。"""
        listener = self.listeners.get(account_id)
        if listener and listener.client:
            return listener.client
        with self._client_lock:
            cached = self.clients.get(account_id)
            if cached:
                return cached
            if time.time() < self._client_fail.get(account_id, 0):
                raise AuthExpired('登录已失效，请重新登录')
            try:
                client = LarkClient(LarkAuth(account_id))
            except Exception:
                self._client_fail[account_id] = time.time() + self.CLIENT_RETRY
                raise
            self._client_fail.pop(account_id, None)
            self.clients[account_id] = client
            return client

    def refresh_profile(self, account_id: str, force: bool = False) -> dict:
        """取飞书里的姓名/头像/公司。资料没过期且不强制时直接用缓存。"""
        account_id = self.require(account_id)
        cur = profile.load(account_id)
        if not force and not profile.stale(cur):
            return cur
        try:
            return profile.refresh(account_id, self.api_client(account_id))
        except Exception as e:
            logger.bind(account=account_id).debug(f'刷新账号资料失败(忽略): {e}')
            return cur

    def _refresh_profile_soon(self, account_id: str, prof: dict):
        """老账号(升级前登录的)也要有名字和头像: 资料过期就后台补一次,失败了隔一阵才重试。"""
        if not profile.stale(prof) or time.time() - self._profile_tried.get(account_id, 0) < self.PROFILE_RETRY:
            return
        self._profile_tried[account_id] = time.time()
        threading.Thread(target=self.refresh_profile, args=(account_id,), daemon=True).start()

    def avatar(self, account_id: str, kind: str, ident: str) -> tuple:
        """返回 (字节, content-type);拿不到返回 (b'', ''),前端退回首字母。kind: user | chat。在线程里调。"""
        account_id = self.require(account_id)
        name = kind + '_' + hashlib.sha1(str(ident).encode()).hexdigest()[:20]
        path, ctype = profile.cached_file(account_id, name)
        if path and time.time() - path.stat().st_mtime < profile.AVATAR_TTL:
            return path.read_bytes(), ctype
        if time.time() < self._avatar_miss.get((account_id, name), 0):
            return (path.read_bytes(), ctype) if path else (b'', '')
        try:
            client = self.api_client(account_id)
            info = profile.chatter_info(client, ident) if kind == 'user' else profile.chat_avatar_info(client, ident)
            data, new_ctype = profile.download_avatar(client.auth, info)
        except Exception as e:
            logger.bind(account=account_id).debug(f'取头像失败(退回首字母): {e}')
            data, new_ctype = b'', ''
        if data:
            profile.write_cache(account_id, name, data, new_ctype)
            return data, new_ctype
        self._avatar_miss[(account_id, name)] = time.time() + self.AVATAR_RETRY
        return (path.read_bytes(), ctype) if path else (b'', '')

    def message_media(self, account_id: str, message_id: int) -> tuple:
        """下载并缓存消息中的图片/表情包，返回 (字节, content-type)。在线程里调。"""
        account_id = self.require(account_id)
        msg = self.storage(account_id).get_message(message_id)
        if not msg:
            return (b'', '')
        meta = _parse_media_meta(msg)
        key = meta.get('key')
        if not key:
            return (b'', '')
        cache_dir = accounts.home_of(account_id) / 'cache' / 'media'
        cache_id = hashlib.sha1(f'{msg.msg_id}:{key}'.encode('utf-8')).hexdigest()[:24]
        bin_path = cache_dir / f'{cache_id}.bin'
        if bin_path.is_file() and bin_path.stat().st_size > 0:
            data = bin_path.read_bytes()
            return (data, _sniff_image_mime(data))
        try:
            auth = LarkAuth(account_id)
            if not auth.cookies:
                return (b'', '')
            url = message_resource_url(str(msg.msg_id), key, str(msg.chat_id), host=auth.region.file_host)
            data, ctype = download_media(auth, url, max_bytes=_MEDIA_MAX_BYTES)
        except Exception as e:
            logger.bind(account=account_id).debug(f'下载消息媒体失败 (id={message_id}): {e}')
            return (b'', '')
        if not data:
            return (b'', '')
        mime = _sniff_image_mime(data, ctype)
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = cache_dir / f'{cache_id}.tmp'
            tmp_path.write_bytes(data)
            tmp_path.replace(bin_path)
        except Exception:
            pass
        return (data, mime)

    # ---------- 网页上的操作 ----------
    def send_message(self, account_id: str, chat_id: str, text: str, root_id: str = None) -> dict:
        """从网页发一条消息。在线程里调。先落库再让回显补全,和 lark send 同一套。"""
        account_id = self.require(account_id)
        client = self.api_client(account_id)
        msg_id = client.send_msg(text, chat_id, root_id=root_id)
        if not msg_id:
            raise ValueError('发送失败，未能确认消息已发出')
        self.storage(account_id).save_sent(msg_id, chat_id, text, client.auth.user_id, root_id=root_id)
        return {'msg_id': msg_id}

    def pull_history(self, account_id: str, chat_id: str, count: int = 50) -> dict:
        """把本地最早一条之前的 count 条历史拉进消息库。在线程里调。"""
        account_id = self.require(account_id)
        client = self.api_client(account_id)
        st = self.storage(account_id)
        oldest = st.oldest_position(chat_id)
        if not oldest:
            info = client.get_chat_info(chat_id) or {}
            oldest = int(info.get('lastMessagePosition') or 0) + 1
        if oldest <= 1:
            return {'pulled': 0, 'at_start': True}
        start = max(1, oldest - count)
        msgs = client.pull_history(chat_id, list(range(start, oldest)))
        names, chat_name, saved = {}, st.get_chat_name(chat_id) or '', 0
        for m in msgs:
            uid = str(m.get('from_id') or '')
            if uid and uid not in names:
                names[uid] = client.get_user_name(uid, chat_id) or ''
            is_own = uid == str(client.auth.user_id)
            if st.save_message(m, sender_name=names.get(uid, ''), chat_name=chat_name, direction='out' if is_own else 'in'):
                saved += 1
        return {'pulled': saved, 'at_start': start <= 1}

    def people(self, account_id: str, query: str = '', ids=()) -> list:
        """按名字搜人(往名单里加人用),或者按 id 取名字(显示名单里已有的人)。在线程里调。"""
        account_id = self.require(account_id)
        if query:
            client = self.api_client(account_id)
            out = []
            for r in client.search(query) or []:
                uid = str(r.get('id') or '')
                if r.get('type') == 'user' and _ID.fullmatch(uid):
                    out.append({'id': uid, 'name': _plain(r.get('title')), 'desc': _plain(r.get('summary'))})
            return [{**p, 'avatar': f'/api/accounts/{account_id}/avatars/user/{p["id"]}'} for p in out[:20]]
        ids = [str(i) for i in ids if _ID.fullmatch(str(i))][:200]
        names = self.storage(account_id).sender_names(ids)
        missing = [i for i in ids if not names.get(i) and not self._names.get((account_id, i))]
        if missing:
            try:
                client = self.api_client(account_id)
                for uid in missing[:30]:
                    self._names[(account_id, uid)] = client.get_user_name(uid, '0') or ''
            except Exception as e:
                logger.bind(account=account_id).debug(f'查名字失败(只显示 id): {e}')
        return [{'id': i, 'name': names.get(i) or self._names.get((account_id, i)) or '', 'desc': '',
                 'avatar': f'/api/accounts/{account_id}/avatars/user/{i}'} for i in ids]

    # ---------- 长期记忆、定时任务 ----------
    def memory(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        items = memory.entries(account_id)
        return {'entries': items, 'used': memory.used(items), 'limit': memory.MEMORY_LIMIT,
                'last_review': accounts.read_meta(account_id).get('memory_review_last') or ''}

    def memory_change(self, account_id: str, action: str, n: int = 0, text: str = '') -> dict:
        account_id = self.require(account_id)
        try:
            if action == 'add':
                memory.add(account_id, text)
            elif action == 'edit':
                memory.edit(account_id, n, text)
            else:
                memory.remove(account_id, n)
        except memory.MemoryEditError as e:
            raise ValueError(str(e))
        return self.memory(account_id)

    def memory_review(self, account_id: str) -> dict:
        """「立即回顾」。在线程里调(要等后台确认开始了没有)。"""
        account_id = self.require(account_id)
        cfg = accounts.get_settings(account_id)
        if not cfg['memory_enabled']:
            raise Conflict('长期记忆没有开启')
        if cfg['agent_backend'] == 'none':
            raise Conflict('没有接入 Agent，无法回顾')
        listener = self.listeners.get(account_id)
        result = listener.review_now() if listener else ''
        if not result:
            raise Conflict('账号运行中才能回顾，请先启动')
        if result == 'empty':
            raise Conflict('最近 24 小时没有聊天，不需要回顾')
        if result == 'busy':
            raise Conflict('上一次回顾还没结束')
        return {'ok': True}

    def tasks(self, account_id: str) -> list:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        aliases = {str(k): str(v).strip() for k, v in (accounts.read_meta(account_id).get('chat_aliases') or {}).items() if str(v).strip()}
        names = {str(c.chat_id): c.name for c in st.list_chats(limit=1000)}
        return [{'id': t.id, 'kind': t.kind, 'when': tasks.describe(t), 'next_run': t.run_at, 'chat_id': t.chat_id,
                 'chat': aliases.get(str(t.chat_id)) or names.get(str(t.chat_id)) or t.chat_id, 'anchor': t.anchor, 'content': t.content, 'created_by': t.created_by}
                for t in st.task_list()]

    def remove_task(self, account_id: str, task_id: int) -> dict:
        account_id = self.require(account_id)
        if not self.storage(account_id).task_remove(task_id):
            raise NotFound(f'没有这个定时任务: {task_id}')
        return {'ok': True}

    # ---------- 数据 ----------
    def overview(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        st = self.storage(account_id)
        counts = st.message_counts()
        days = st.daily_counts(7)
        muted = {str(c) for c in (accounts.get_settings(account_id).get('muted_chats') or [])}
        all_chats = st.list_chats(limit=1000)
        aliases = {str(k): str(v).strip() for k, v in (accounts.read_meta(account_id).get('chat_aliases') or {}).items() if str(v).strip()}
        names = {str(c.chat_id): c.name for c in all_chats}
        visible_chats = [c for c in all_chats if str(c.chat_id) not in muted]
        recent_rows = [m for m in st.recent_messages(limit=40) if str(m.chat_id) not in muted][:12]
        return {
            'counts': {'in': counts.get('in', 0), 'out': counts.get('out', 0)},
            'chats': len(visible_chats),
            'sessions': [{
                'key': s.session_key, 'chat_id': s.chat_id, 'anchor': s.anchor, 'started': bool(s.started),
                'msg_count': s.msg_count,
                'last_active': s.last_active.strftime('%m-%d %H:%M') if s.last_active else '',
            } for s in st.list_sessions(limit=20) if str(s.chat_id) not in muted],
            'recent': [{
                'id': m.id, 'time': m.create_time, 'direction': m.direction, 'chat_id': m.chat_id,
                'chat': aliases.get(str(m.chat_id)) or m.chat_name or names.get(str(m.chat_id)) or m.chat_id,
                'sender': m.sender_name or m.sender_id, 'sender_id': m.sender_id, 'type': m.msg_type_name,
                'content': (m.content or '')[:200],
            } for m in recent_rows],
            'days': days,
        }

    def _agent_enabled(self, triggers: dict, chat_id: str) -> bool:
        chat_id = str(chat_id)
        include = [str(c) for c in triggers.get('include_chats') or []]
        exclude = [str(c) for c in triggers.get('exclude_chats') or []]
        if chat_id in exclude:
            return False
        if triggers.get('allow_all_chats', False):
            return True
        return chat_id in include

    def chats(self, account_id: str) -> list:
        account_id = self.require(account_id)
        me = LarkAuth(account_id).user_id
        cfg = accounts.get_settings(account_id)
        meta = accounts.read_meta(account_id)
        triggers = cfg['triggers']
        muted = {str(c) for c in (cfg.get('muted_chats') or [])}
        unread = {str(c) for c in (meta.get('unread_chats') or [])}
        aliases = {str(k): str(v).strip() for k, v in (meta.get('chat_aliases') or {}).items() if str(v).strip()}
        raw = self.storage(account_id).chat_summaries(me=me)
        out = [c for c in raw if str(c['chat_id']) not in muted]
        for c in out:
            cid = str(c['chat_id'])
            kind, ident = ('user', c['peer_id']) if c['chat_type'] == 1 and c['peer_id'] else ('chat', cid)
            c['avatar'] = f'/api/accounts/{account_id}/avatars/{kind}/{ident}'
            c['agent_enabled'] = self._agent_enabled(triggers, cid)
            c['unread'] = cid in unread
            raw_name = c.get('name') or ''
            alias = aliases.get(cid, '')
            c['raw_name'] = raw_name
            c['alias'] = alias
            c['name'] = alias or raw_name
        return out

    def topics(self, account_id: str, chat_id: str) -> list:
        account_id = self.require(account_id)
        return self.storage(account_id).topic_summaries(chat_id)

    def chat_messages(self, account_id: str, chat_id: str, anchor: str = None, before: tuple = None, limit: int = 50) -> dict:
        account_id = self.require(account_id)
        limit = max(1, min(limit, 200))
        st = self.storage(account_id)
        rows, has_more = st.chat_page(chat_id, anchor=anchor, before=before, limit=limit)
        by_agent = st.agent_sent_ids(m.msg_id for m in rows if m.direction == 'out')
        items = []
        for m in rows:
            item = {
                'id': m.id, 'msg_id': m.msg_id, 'time': m.create_time, 'direction': m.direction,
                'sender': m.sender_name or m.sender_id, 'sender_id': m.sender_id, 'type': m.msg_type_name,
                'content': m.content or '', 'anchor': m.anchor or '', 'agent': m.msg_id in by_agent,
            }
            mm = _parse_media_meta(m)
            if mm:
                item['media'] = {
                    'kind': mm['kind'],
                    'url': f'/api/accounts/{account_id}/media/{m.id}',
                    'width': mm['width'],
                    'height': mm['height'],
                }
            items.append(item)
        return {
            'has_more': has_more,
            'messages': items,
        }

    def outbound_messages(self, account_id: str, source: str = 'all', days: int = 0, before: tuple = None, limit: int = 50) -> dict:
        """全部发出消息记录（用于安全审计与回查，不按免打扰过滤）。"""
        account_id = self.require(account_id)
        if source not in ('all', 'agent', 'user'):
            source = 'all'
        days = max(0, min(int(days or 0), 3650))
        limit = max(1, min(int(limit or 50), 200))
        st = self.storage(account_id)
        rows, has_more, by_agent, counts = st.outbound_page(source=source, days=days, before=before, limit=limit)
        cfg = accounts.get_settings(account_id)
        meta = accounts.read_meta(account_id)
        muted = {str(c) for c in (cfg.get('muted_chats') or []) if str(c).strip()}
        aliases = {str(k): str(v).strip() for k, v in (meta.get('chat_aliases') or {}).items() if str(v).strip()}
        saved_muted_names = meta.get('muted_chat_names') or {}
        chat_map = {str(c.chat_id): (c.name or '', c.chat_type or 0) for c in st.list_chats(limit=5000)}
        items = []
        for m in rows:
            cid = str(m.chat_id)
            chat_name_from_db, chat_type_from_db = chat_map.get(cid, ('', 0))
            raw_name = chat_name_from_db or m.chat_name or saved_muted_names.get(cid) or ''
            alias = aliases.get(cid, '')
            items.append({
                'id': m.id,
                'msg_id': m.msg_id,
                'time': m.create_time,
                'chat_id': cid,
                'chat': alias or raw_name or cid,
                'chat_alias': alias,
                'chat_raw_name': raw_name,
                'chat_type': chat_type_from_db or m.chat_type or 0,
                'chat_muted': cid in muted,
                'type': m.msg_type_name,
                'content': m.content or '',
                'anchor': m.anchor or '',
                'agent': m.msg_id in by_agent,
            })
        next_before = f'{rows[-1].create_time}_{rows[-1].id}' if has_more and rows else None
        return {
            'messages': items,
            'has_more': has_more,
            'next_before': next_before,
            'counts': counts,
        }

    def stats(self, account_id: str) -> dict:
        account_id = self.require(account_id)
        days = self.storage(account_id).daily_counts(7)
        return {'days': days, 'total_in': sum(d['in'] for d in days), 'total_out': sum(d['out'] for d in days)}

    def runtimes(self) -> list:
        """本机 agent CLI 的安装情况(路径+版本)。版本查询要起子进程,缓存 60 秒。"""
        now = time.time()
        cached = self._runtime_cache.get('v')
        if cached and now - cached[0] < 60:
            return cached[1]
        out = []
        for key, info in BACKENDS.items():
            if not info['binary']:
                continue
            path = shutil.which(info['binary'])
            version = ''
            if path:
                try:
                    r = subprocess.run([path, '--version'], capture_output=True, timeout=8, text=True, encoding='utf-8', errors='replace')
                    text = (r.stdout or r.stderr).strip()
                    version = text.splitlines()[0][:80] if text else ''
                except Exception:
                    version = ''
            out.append({'id': key, 'label': info['label'], 'binary': info['binary'], 'installed': bool(path),
                        'path': path or '', 'version': version})
        self._runtime_cache['v'] = (now, out)
        return out

    def meta(self) -> dict:
        from .. import __version__
        return {
            'version': __version__,
            'backends': [{'id': k, 'label': v['label'], 'installed': (not v['binary']) or bool(shutil.which(v['binary']))}
                         for k, v in BACKENDS.items()],
            'regions': [{'id': r.name, 'label': r.label} for r in REGIONS.values()],
            'server_time': time.time(),
        }

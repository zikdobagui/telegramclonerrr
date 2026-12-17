"""Persistent group campaigns with explicit controls for Telegram operations."""
import asyncio
import csv
import io
import json
import logging
import os
import re
import random
import sqlite3
import threading
import time
from contextlib import AsyncExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
from datetime import datetime
from zoneinfo import ZoneInfo
from runtime_diagnostics import observe_asyncio_error, observe_phase, report_exception


BRASILIA_TIMEZONE = ZoneInfo('America/Sao_Paulo')
SOURCE_PAGE_INTERVAL = 2
GROUP_MONITOR_TIMEOUT = 3
CONFIRMATION_TIMEOUT = 35
CONFIRMATION_ACCOUNT_TIMEOUT = 10
SOURCE_PREPARATION_TIMEOUT = 10
INVITE_LOG_CONTEXT = ContextVar('campaign_invite_log_context', default=None)


def contextual_invite(function):
    @wraps(function)
    async def wrapped(self, group, name, payload, reserve_identity):
        context = {'slot': group.get('slot'), 'session': name,
                   'lead_id': getattr(reserve_identity, 'lead_id', None)}
        token = INVITE_LOG_CONTEXT.set(context)
        try:
            return await function(self, group, name, payload, reserve_identity)
        finally:
            INVITE_LOG_CONTEXT.reset(token)
    return wrapped



def brasilia_time(value, fmt='%d/%m/%Y %H:%M'):
    """Format legacy local timestamps in the timezone shown by the dashboard."""
    return datetime.fromtimestamp(value.timestamp(), BRASILIA_TIMEZONE).strftime(fmt)

LEGACY_CHANNEL_CONSTRUCTOR = '0aadfc8f'
LEGACY_CHAT_INVITE_CONSTRUCTOR = 'cde0ec40'


def register_legacy_channel_constructor():
    """Read Channel objects returned by Telegram API sessions on layer 181.

    Telegram can keep an API ID on an older negotiated layer.  In that case it
    returns ``channel#aadfc8f`` even when the installed Telethon schema only
    contains newer Channel constructors.  Registering this small reader turns
    that response into Telethon's current Channel object, which keeps the rest
    of the client (including InviteToChannelRequest) unchanged.
    """
    try:
        from telethon.tl import alltlobjects, types
    except ImportError:
        return
    constructor_id = int(LEGACY_CHANNEL_CONSTRUCTOR, 16)
    if constructor_id in alltlobjects.tlobjects:
        return

    class LegacyChannel:
        CONSTRUCTOR_ID = constructor_id

        @classmethod
        def from_reader(cls, reader):
            flags = reader.read_int()
            flags2 = reader.read_int()
            channel_id = reader.read_long()
            access_hash = reader.read_long() if flags & 8192 else None
            title = reader.tgread_string()
            username = reader.tgread_string() if flags & 64 else None
            photo = reader.tgread_object()
            date = reader.tgread_date()

            def vector():
                reader.read_int()  # vector constructor
                return [reader.tgread_object() for _ in range(reader.read_int())]

            restriction_reason = vector() if flags & 512 else None
            admin_rights = reader.tgread_object() if flags & 16384 else None
            banned_rights = reader.tgread_object() if flags & 32768 else None
            default_banned_rights = reader.tgread_object() if flags & 262144 else None
            participants_count = reader.read_int() if flags & 131072 else None
            usernames = vector() if flags2 & 1 else None
            stories_max_id = reader.read_int() if flags2 & 16 else None
            color = reader.tgread_object() if flags2 & 128 else None
            profile_color = reader.tgread_object() if flags2 & 256 else None
            emoji_status = reader.tgread_object() if flags2 & 512 else None
            level = reader.read_int() if flags2 & 1024 else None
            return types.Channel(
                id=channel_id, title=title, photo=photo, date=date,
                creator=bool(flags & 1), left=bool(flags & 4),
                broadcast=bool(flags & 32), verified=bool(flags & 128),
                megagroup=bool(flags & 256), restricted=bool(flags & 512),
                signatures=bool(flags & 2048), min=bool(flags & 4096),
                scam=bool(flags & 524288), has_link=bool(flags & 1048576),
                has_geo=bool(flags & 2097152), slowmode_enabled=bool(flags & 4194304),
                call_active=bool(flags & 8388608), call_not_empty=bool(flags & 16777216),
                fake=bool(flags & 33554432), gigagroup=bool(flags & 67108864),
                noforwards=bool(flags & 134217728), join_to_send=bool(flags & 268435456),
                join_request=bool(flags & 536870912), forum=bool(flags & 1073741824),
                stories_hidden=bool(flags2 & 2), stories_hidden_min=bool(flags2 & 4),
                stories_unavailable=bool(flags2 & 8), access_hash=access_hash,
                username=username, restriction_reason=restriction_reason,
                admin_rights=admin_rights, banned_rights=banned_rights,
                default_banned_rights=default_banned_rights,
                participants_count=participants_count, usernames=usernames,
                stories_max_id=stories_max_id, color=color,
                profile_color=profile_color, emoji_status=emoji_status, level=level)

    alltlobjects.tlobjects[constructor_id] = LegacyChannel


def register_legacy_chat_invite_constructor():
    """Read ``chatInvite#cde0ec40`` returned by older Telegram API layers.

    Telethon 1.42 ships a newer ChatInvite constructor. Some accounts still
    receive the layer-181 constructor while resolving a private invite link.
    Registering this reader lets the normal invite flow continue safely.
    """
    try:
        from telethon.tl import alltlobjects, types
    except ImportError:
        return
    constructor_id = int(LEGACY_CHAT_INVITE_CONSTRUCTOR, 16)
    if constructor_id in alltlobjects.tlobjects:
        return

    class LegacyChatInvite:
        CONSTRUCTOR_ID = constructor_id

        @classmethod
        def from_reader(cls, reader):
            flags = reader.read_int()
            title = reader.tgread_string()
            about = reader.tgread_string() if flags & 32 else None
            photo = reader.tgread_object()
            participants_count = reader.read_int()

            participants = None
            if flags & 16:
                reader.read_int()  # vector constructor
                participants = [reader.tgread_object() for _ in range(reader.read_int())]

            color = reader.read_int()
            return types.ChatInvite(
                title=title,
                about=about,
                photo=photo,
                participants_count=participants_count,
                participants=participants,
                color=color,
                channel=bool(flags & 1),
                broadcast=bool(flags & 2),
                public=bool(flags & 4),
                megagroup=bool(flags & 8),
                request_needed=bool(flags & 64),
                verified=bool(flags & 128),
                scam=bool(flags & 256),
                fake=bool(flags & 512)
            )

    alltlobjects.tlobjects[constructor_id] = LegacyChatInvite


register_legacy_channel_constructor()
register_legacy_chat_invite_constructor()


def day_key():
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo('America/Sao_Paulo')).date().isoformat()


def transient_request(error):
    return bool(re.fullmatch(r'An error occurred while communicating with DC \d+(?: \(caused by \w+\))?', str(error))) or bool(re.fullmatch(r'Request was unsuccessful \d+ time\(s\)', str(error))) or isinstance(error, (TimeoutError, ConnectionError)) or type(error).__name__ in {'ServerError', 'RpcCallFailError', 'TimedOutError', 'InterdcCallErrorError', 'InterdcCallRichErrorError'}


def sqlite_lock_error(error):
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, 'sqlite_errorcode', None)
    if code is not None:
        return (code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    return str(error).lower().startswith(('database is locked', 'database table is locked', 'database schema is locked'))


class CampaignSessionDatabaseBusy(TimeoutError):
    """SQLite contention while opening a session, before a group request."""


def session_auth_error(error):
    """Identify account authorization failures, including wrapped/saved errors."""
    for _ in range(8):
        if error is None:
            break
        kind, message = type(error).__name__, str(error).lower()
        if kind in {'AuthKeyDuplicatedError', 'AuthKeyUnregisteredError', 'AuthKeyInvalidError',
                    'AuthKeyNotFound', 'SessionRevokedError', 'SessionExpiredError',
                    'UserDeactivatedBanError', 'UserDeactivatedError', 'UnauthorizedError'} or any(
                text in message for text in ('authkeyduplicated', 'auth_key_duplicated',
                    'authorization key (session file) was used under two different ip addresses',
                    'authkeyunregistered', 'auth_key_unregistered', 'authkeyinvalid', 'auth_key_invalid',
                    'authkeynotfound', 'unauthorizederror', 'userdeactivatederror', 'sessionrevoked', 'session_revoked',
                    'sessionexpired', 'session_expired', 'userdeactivatedban', 'user_deactivated_ban',
                    'sessão não autorizada')) or ('sessão ' in message and ' não autorizada' in message):
            return error
        error = getattr(error, '__cause__', None) or getattr(error, '__context__', None)
    return None


def auth_session_name(error, fallback):
    cause = session_auth_error(error)
    return getattr(cause, 'session_name', None) or fallback


def session_restriction(error):
    """Whether Telegram rejected the *account*, rather than the target group.

    These failures must rotate the account pool.  Treating them as a group
    failure used to put an otherwise healthy group into the review queue.
    """
    kind = type(error).__name__
    message = str(error).lower()
    return kind in {'FloodWaitError', 'PeerFloodError', 'UserRestrictedError'} or any(text in message for text in (
        'spam-reported', 'account is limited', 'cannot message non-contacts',
        'check @spambot', 'peer flood', 'user restricted',
    ))


def session_start_wait_message(name):
    return (f'Sessão {name} já está marcada com limitação/flood. FloodWait com prazo '
            'retoma automaticamente quando a espera termina; PeerFlood ou limitação '
            'sem prazo exige revisão da conta no @SpamBot.')


def frozen_account(error):
    for _ in range(6):
        if error is None:
            return False
        if type(error).__name__ in {'FrozenMethodInvalidError', 'FrozenParticipantMissingError'}:
            return True
        error = error.__cause__
    return False


def frozen_sessions(data_dir):
    try:
        with open(os.path.join(data_dir, 'session_frozen.json'), encoding='utf-8') as source:
            value = json.load(source)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def mark_session_frozen(data_dir, name):
    from data_store import atomic_write_json
    saved = frozen_sessions(data_dir)
    saved[name] = {'detected': time.time(), 'reason': 'Conta congelada pelo Telegram. Requer revisão no aplicativo oficial; não há prazo automático de liberação.'}
    atomic_write_json(os.path.join(data_dir, 'session_frozen.json'), saved)


def session_authorization_wait(data_dir, name):
    """Authorization failures stay suspended until an explicit successful validation."""
    from data_store import load_json_file
    details = load_json_file(os.path.join(data_dir, 'session_flood_details.json'), {})
    detail = details.get(name, {}) if isinstance(details, dict) else {}
    if isinstance(detail, dict) and session_auth_error(ValueError(
            str(detail.get('kind', '')) + ': ' + str(detail.get('reason', '')))):
        return detail
    return None


def clear_session_authorization_wait(data_dir, name):
    """Call only after Telegram confirms this session is authorized."""
    from data_store import load_json_file, atomic_write_json
    if session_authorization_wait(data_dir, name) is None:
        return False
    for filename in ('session_flood_details.json', 'session_floods.json'):
        path = os.path.join(data_dir, filename)
        values = load_json_file(path, {})
        if isinstance(values, dict):
            values.pop(name, None)
            atomic_write_json(path, values)
    return True


def session_wait_until(data_dir, session_name):
    """Read the shared session cooldown file without failing a campaign."""
    if session_name in frozen_sessions(data_dir) or session_authorization_wait(data_dir, session_name):
        return datetime.max
    try:
        with open(os.path.join(data_dir, 'session_floods.json'), encoding='utf-8') as source:
            value = json.load(source).get(session_name)
        # Older installations saved just the ISO date.  Keep those waits
        # valid while newer entries also preserve a human-readable reason.
        if isinstance(value, dict):
            value = value.get('until')
        until = datetime.fromisoformat(value) if value else None
        return until if until and until > datetime.now() else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def session_wait_details(data_dir, session_names):
    """Return the persisted Telegram restrictions in a display-safe form."""
    try:
        with open(os.path.join(data_dir, 'session_floods.json'), encoding='utf-8') as source:
            saved = json.load(source)
        if not isinstance(saved, dict):
            saved = {}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        saved = {}
    try:
        with open(os.path.join(data_dir, 'session_flood_details.json'), encoding='utf-8') as source:
            details = json.load(source)
        if not isinstance(details, dict):
            details = {}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        details = {}
    result = []
    frozen = frozen_sessions(data_dir)
    for name in session_names:
        if name in frozen:
            result.append({'name': name, 'until': None, 'until_text': 'revisão manual no Telegram', 'requires_review': True, 'reason': frozen[name].get('reason', 'Conta congelada'), 'kind': 'FrozenMethodInvalidError'})
            continue
        auth = session_authorization_wait(data_dir, name)
        if auth:
            result.append({'name': name, 'until': None, 'until_text': 'reconectar e validar a sessão',
                           'requires_review': True, 'review_label': 'Reconectar e validar a sessão; esperar não recupera a autorização',
                           'reason': auth.get('reason', ''), 'kind': auth.get('kind', '')})
            continue
        raw = saved.get(name)
        value = raw.get('until') if isinstance(raw, dict) else raw
        try:
            until = datetime.fromisoformat(value) if value else None
        except (TypeError, ValueError):
            until = None
        if until and until > datetime.now():
            detail = details.get(name) if isinstance(details.get(name), dict) else {}
            # Support entries written by the first version of this UI, while
            # keeping session_floods.json compatible with every other worker.
            if isinstance(raw, dict):
                detail = {**raw, **detail}
            kind = str(detail.get('kind') or '')
            reason = str(detail.get('reason') or 'Limitação/flood registrada anteriormente.')
            review_label = ''
            if kind in {'AuthKeyDuplicatedError', 'AuthKeyUnregisteredError', 'AuthKeyInvalidError',
                        'AuthKeyNotFound', 'SessionRevokedError', 'SessionExpiredError', 'UnauthorizedError'} or session_auth_error(ValueError(reason)):
                review_label = 'Reconectar a sessão; esperar não recupera a autorização'
            elif kind in {'PeerFloodError', 'UserRestrictedError'} or session_restriction(ValueError(reason)):
                review_label = 'Revisar a restrição no Telegram/@SpamBot; sem prazo de liberação informado'
            result.append({
                'name': name,
                'until': until.timestamp(),
                'until_text': brasilia_time(until),
                'reason': reason,
                'kind': kind,
                # This deadline controls the next local probe. It is not a
                # promise that an invalid key/spam restriction will recover.
                'requires_review': bool(review_label),
                'review_label': review_label,
            })
    return result


def expired_session_waits(data_dir, session_names):
    """Names whose stored cooldown elapsed and must be tested again now."""
    try:
        with open(os.path.join(data_dir, 'session_floods.json'), encoding='utf-8') as source:
            saved = json.load(source)
        if not isinstance(saved, dict):
            return []
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return []
    expired = []
    for name in session_names:
        if session_authorization_wait(data_dir, name):
            continue
        raw = saved.get(name)
        value = raw.get('until') if isinstance(raw, dict) else raw
        try:
            until = datetime.fromisoformat(value) if value else None
        except (TypeError, ValueError):
            until = None
        if until and until <= datetime.now():
            expired.append(name)
    return expired


def place_session_on_wait(data_dir, session_name, error, seconds_override=None):
    """Persist an account restriction so every worker skips this session.

    Telegram supplies a duration for FloodWait.  Spam restrictions do not have
    one, so use a conservative 24-hour wait and let the user retry it later.
    """
    seconds = max(1, int(getattr(error, 'seconds', 0) or 0))
    if seconds_override is not None:
        seconds = max(1, int(seconds_override))
    elif session_auth_error(error) is not None:
        seconds = 300  # Authorization errors are indefinite (until=datetime.max); requires manual clear_session_authorization_wait()
    elif not getattr(error, 'seconds', None):
        seconds = 24 * 60 * 60
    until = datetime.max if session_auth_error(error) is not None else datetime.now() + __import__('datetime').timedelta(seconds=seconds)
    path = os.path.join(data_dir, 'session_floods.json')
    try:
        data = {}
        if os.path.exists(path):
            with open(path, encoding='utf-8') as source:
                data = json.load(source)
        if not isinstance(data, dict):
            data = {}
        # This file is shared by all Telegram workers.  Its values must stay
        # ISO strings; richer UI-only context is stored separately below.
        data[session_name] = until.isoformat()
        with open(path, 'w', encoding='utf-8') as output:
            json.dump(data, output, ensure_ascii=False, indent=2)
        details_path = os.path.join(data_dir, 'session_flood_details.json')
        details = {}
        if os.path.exists(details_path):
            with open(details_path, encoding='utf-8') as source:
                details = json.load(source)
        if not isinstance(details, dict):
            details = {}
        details[session_name] = {
            'kind': type(error).__name__,
            'reason': str(error)[:500] or 'Conta limitada pelo Telegram.',
        }
        with open(details_path, 'w', encoding='utf-8') as output:
            json.dump(details, output, ensure_ascii=False, indent=2)
    except (OSError, TypeError, json.JSONDecodeError):
        # The current process still skips it; failure to persist must not put a
        # healthy group into review.
        pass
    return until


def expired_group_invite(error):
    """Only failures while entering the group, before any member invite."""
    if type(error).__name__ in {'InviteHashExpiredError', 'InviteHashInvalidError'}:
        return True
    message = str(error).lower()
    return 'checkchatinviterequest' in message and (
        'has expired' in message or 'invite hash has expired' in message or 'invite hash is invalid' in message)


def recoverable_invite_peer_error(error):
    """Identifica falha local do Telethon que não invalida o grupo já salvo."""
    message = str(error).lower()
    return 'inputpeer' in message and 'invitetochannelrequest' in message and ('nonetype' in message or 'none type' in message)


def admin_username(value):
    username = str(value or '').strip().removeprefix('@')
    if username and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', username):
        raise ValueError('Informe um @username válido para o administrador')
    return username


def admin_usernames(value):
    values = value if isinstance(value, list) else re.split(r'[\s,;]+', str(value or '').strip())
    result = []
    seen = set()
    for value in values:
        username = admin_username(value)
        if username and username.lower() not in seen:
            seen.add(username.lower())
            result.append(username)
    return result


def integer(value, label, low=1, high=10000):
    try:
        result = int(value)
    except (ValueError, TypeError):
        raise ValueError(f'{label}: informe um número inteiro')
    if not low <= result <= high:
        raise ValueError(f'{label}: use um valor entre {low} e {high}')
    return result


# Drive the lookup from each delivery. Both branches use indexed identity
# lookups, even when SQLite chooses not to index a computed CTE.
DELIVERY_CONTACT_SELECTED = """
    (EXISTS (
        SELECT 1 FROM campaign_leads direct
        JOIN leads identity ON identity.id=direct.lead_id
        WHERE direct.campaign_id=d.campaign_id
          AND direct.lead_id=COALESCE(l.canonical_id,l.id)
          AND identity.canonical_id IS NULL
    ) OR EXISTS (
        SELECT 1 FROM leads alias
        CROSS JOIN campaign_leads linked
        WHERE alias.canonical_id=COALESCE(l.canonical_id,l.id)
          AND linked.campaign_id=d.campaign_id AND linked.lead_id=alias.id
    ))
"""


_CAMPAIGN_WRITE_LOCKS = {}
_CAMPAIGN_WRITE_LOCKS_GUARD = threading.Lock()


def campaign_write_lock(path):
    key = os.path.normcase(os.path.abspath(path))
    with _CAMPAIGN_WRITE_LOCKS_GUARD:
        return _CAMPAIGN_WRITE_LOCKS.setdefault(key, threading.RLock())


class CampaignSQLiteConnection(sqlite3.Connection):
    """Serialize write transactions for one campaign DB within this process."""

    def __init__(self, *args, campaign_lock=None, lock_timeout=30, **kwargs):
        super().__init__(*args, **kwargs)
        self._campaign_lock = campaign_lock
        self._campaign_lock_timeout = lock_timeout
        self._campaign_lock_held = False

    def _acquire_for_write(self, sql):
        if self._campaign_lock_held or self._campaign_lock is None:
            return
        statement = re.sub(r'^(?:\s|--[^\n]*\n|/\*.*?\*/)*', '', str(sql), flags=re.S).upper()
        match = re.match(r'([A-Z]+)', statement)
        command = match.group(1) if match else ''
        writes = command in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'CREATE', 'DROP', 'ALTER', 'REINDEX', 'VACUUM'}
        writes = writes or bool(re.match(r'BEGIN\s+(?:IMMEDIATE|EXCLUSIVE)\b', statement))
        # foreign_keys is connection-local; journal_mode changes the shared DB.
        writes = writes or bool(re.match(r'PRAGMA\s+journal_mode\s*=', statement))
        if not writes:
            return
        if self._campaign_lock_timeout is None:
            acquired = self._campaign_lock.acquire()
        elif self._campaign_lock_timeout <= 0:
            acquired = self._campaign_lock.acquire(blocking=False)
        else:
            acquired = self._campaign_lock.acquire(timeout=self._campaign_lock_timeout)
        if not acquired:
            raise sqlite3.OperationalError('database is locked')
        self._campaign_lock_held = True

    def execute(self, sql, parameters=(), /):
        self._acquire_for_write(sql)
        return super().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters, /):
        self._acquire_for_write(sql)
        return super().executemany(sql, seq_of_parameters)

    def executescript(self, sql_script, /):
        self._acquire_for_write('CREATE ')
        return super().executescript(sql_script)

    def _release_campaign_lock(self):
        if self._campaign_lock_held:
            self._campaign_lock_held = False
            self._campaign_lock.release()

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self._release_campaign_lock()

    def close(self):
        try:
            return super().close()
        finally:
            self._release_campaign_lock()


class CampaignStore:
    def __init__(self, directory):
        os.makedirs(directory, exist_ok=True)
        self.path = os.path.join(directory, 'group_campaigns.db')
        self._write_lock = campaign_write_lock(self.path)
        with self.db() as conn:
            if conn.execute('PRAGMA journal_mode').fetchone()[0] != 'wal':
                conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript('''
                CREATE TABLE IF NOT EXISTS campaigns (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, settings TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'paused', error TEXT NOT NULL DEFAULT '',
                    created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS groups (
                    id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
                    slot INTEGER NOT NULL, title TEXT NOT NULL, daily_limit INTEGER NOT NULL,
                    reference TEXT NOT NULL DEFAULT '', channel_id TEXT, access_hash TEXT,
                    creator TEXT NOT NULL DEFAULT '', invite TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending', current INTEGER NOT NULL DEFAULT 1,
                    warm_until REAL NOT NULL DEFAULT 0, next_message REAL NOT NULL DEFAULT 0,
                    message_index INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
                CREATE UNIQUE INDEX IF NOT EXISTS current_slot ON groups(campaign_id,slot) WHERE current=1;
                CREATE TABLE IF NOT EXISTS ownership_transfers (
                    group_id INTEGER PRIMARY KEY REFERENCES groups(id) ON DELETE CASCADE,
                    username TEXT NOT NULL, user_id TEXT NOT NULL, access_hash TEXT NOT NULL,
                    status TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS group_deletions (
                    group_id INTEGER PRIMARY KEY REFERENCES groups(id) ON DELETE CASCADE,
                    status TEXT NOT NULL, previous_status TEXT NOT NULL,
                    previous_error TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS group_member_counts (
                    group_id INTEGER PRIMARY KEY REFERENCES groups(id) ON DELETE CASCADE,
                    count INTEGER, updated REAL NOT NULL DEFAULT 0,
                    next_check REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY, payload TEXT NOT NULL, created REAL NOT NULL,
                    canonical_id INTEGER REFERENCES leads(id));
                CREATE TABLE IF NOT EXISTS campaign_lead_references (
                    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    lead_id INTEGER NOT NULL REFERENCES leads(id),
                    session_name TEXT NOT NULL, access_hash TEXT NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY(campaign_id,lead_id,session_name));
                CREATE TABLE IF NOT EXISTS campaign_source_collectors (
                    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    source_link TEXT NOT NULL, session_name TEXT NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY(campaign_id,source_link));
                CREATE TABLE IF NOT EXISTS campaign_source_scan_progress (
                    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    source_link TEXT NOT NULL, session_name TEXT NOT NULL,
                    offset INTEGER NOT NULL DEFAULT 0, refreshed INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(campaign_id,source_link,session_name));
                CREATE TABLE IF NOT EXISTS delivery_reference_waits (
                    delivery_id INTEGER PRIMARY KEY REFERENCES deliveries(id) ON DELETE CASCADE,
                    retry_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS delivery_session_waits (
                    delivery_id INTEGER NOT NULL REFERENCES deliveries(id) ON DELETE CASCADE,
                    session_name TEXT NOT NULL, retry_at REAL NOT NULL,
                    PRIMARY KEY(delivery_id,session_name));
                CREATE INDEX IF NOT EXISTS campaign_reference_session
                    ON campaign_lead_references(campaign_id,session_name,lead_id);
                CREATE TABLE IF NOT EXISTS campaign_leads (
                    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    lead_id INTEGER NOT NULL REFERENCES leads(id),
                    PRIMARY KEY(campaign_id,lead_id));
                CREATE TABLE IF NOT EXISTS campaign_lead_exclusions (
                    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
                    lead_id INTEGER NOT NULL REFERENCES leads(id),
                    reason TEXT NOT NULL, created REAL NOT NULL,
                    PRIMARY KEY(campaign_id,lead_id));
                CREATE TABLE IF NOT EXISTS campaign_sources (
                    campaign_id INTEGER PRIMARY KEY REFERENCES campaigns(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL, imported REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS aliases (
                    alias TEXT PRIMARY KEY, lead_id INTEGER NOT NULL REFERENCES leads(id));
                CREATE INDEX IF NOT EXISTS lead_identity ON leads(canonical_id);
                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
                    group_id INTEGER NOT NULL REFERENCES groups(id), slot INTEGER NOT NULL,
                    lead_id INTEGER NOT NULL REFERENCES leads(id), scope INTEGER NOT NULL,
                    day TEXT NOT NULL, status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', resolved_id TEXT,
                    UNIQUE(campaign_id,lead_id,scope));
                CREATE UNIQUE INDEX IF NOT EXISTS delivered_identity ON deliveries(campaign_id,scope,resolved_id) WHERE resolved_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS delivery_quota ON deliveries(campaign_id,slot,day,status);
                CREATE INDEX IF NOT EXISTS delivery_task_quota ON deliveries(campaign_id,day,status);
                CREATE INDEX IF NOT EXISTS delivery_retry_queue ON deliveries(campaign_id,group_id,status,id);
                CREATE INDEX IF NOT EXISTS delivery_group_status ON deliveries(group_id,status);

                CREATE TABLE IF NOT EXISTS delivery_reference_failures (
                    delivery_id INTEGER NOT NULL REFERENCES deliveries(id) ON DELETE CASCADE,
                    session_name TEXT NOT NULL, error TEXT NOT NULL,
                    PRIMARY KEY(delivery_id,session_name));
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL, message TEXT NOT NULL, created REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS campaign_event_history ON events(campaign_id,id);
            ''')
            conn.execute('CREATE TABLE IF NOT EXISTS quota_cycles (campaign_id INTEGER NOT NULL, scope INTEGER NOT NULL, token TEXT NOT NULL, started REAL NOT NULL, expires REAL NOT NULL, PRIMARY KEY(campaign_id,scope))')
            conn.execute('CREATE TABLE IF NOT EXISTS log_clears (campaign_id INTEGER PRIMARY KEY, through_id INTEGER NOT NULL)')
            if 'started_at' not in {row['name'] for row in conn.execute('PRAGMA table_info(campaigns)')}:
                conn.execute('ALTER TABLE campaigns ADD COLUMN started_at REAL')
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(deliveries)')}
            if 'confirmed_at' not in columns:
                conn.execute('ALTER TABLE deliveries ADD COLUMN confirmed_at REAL')
            for column in ('resolved_hash', 'session_name'):
                if column not in columns:
                    conn.execute(f'ALTER TABLE deliveries ADD COLUMN {column} TEXT')

    def quota_cycle(self, conn, cid, scope, create=False):
        now = time.time()
        row = conn.execute('SELECT * FROM quota_cycles WHERE campaign_id=? AND scope=?', (cid, scope)).fetchone()
        if row and row['expires'] > now:
            return row['token'], row['expires']
        legacy_day = day_key()
        legacy = not row and conn.execute('SELECT 1 FROM deliveries WHERE campaign_id=? AND day=?' + (' AND slot=?' if scope else '') + ' LIMIT 1', (cid, legacy_day, scope) if scope else (cid, legacy_day)).fetchone()
        # A dashboard read can already hold a WAL snapshot. Only the claim
        # transaction, which starts with BEGIN IMMEDIATE, may migrate a cycle.
        if not create:
            return (legacy_day if legacy else '__no_active_cycle__'), None
        token = f'cycle:{cid}:{scope}:{now:.6f}'
        conn.execute('INSERT OR REPLACE INTO quota_cycles VALUES(?,?,?,?,?)', (cid, scope, token, now, now + 86400))
        if legacy:
            conn.execute('UPDATE deliveries SET day=? WHERE campaign_id=? AND day=?' + (' AND slot=?' if scope else ''), (token, cid, legacy_day, scope) if scope else (token, cid, legacy_day))
        return token, now + 86400

    def reservation(self, did, name):
        def reserve(uid):
            return self.reserve_identity(did, uid)
        def reference(user):
            with self.db() as conn:
                conn.execute('UPDATE deliveries SET resolved_hash=?,session_name=? WHERE id=?', (str(user.access_hash), name, did))
        reserve.record_reference = reference
        with self.db() as conn:
            row = conn.execute('SELECT lead_id FROM deliveries WHERE id=?', (did,)).fetchone()
        reserve.lead_id = row['lead_id'] if row else None
        return reserve

    @contextmanager
    def db(self, timeout=30):
        conn = sqlite3.connect(
            self.path, timeout=timeout,
            factory=lambda *args, **kwargs: CampaignSQLiteConnection(
                *args, campaign_lock=self._write_lock, lock_timeout=timeout, **kwargs))
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            with conn:
                yield conn
        finally:
            conn.close()

    def event(self, cid, message):
        try:
            with self.db(timeout=.75) as conn:
                conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)', (cid, message[:1000], time.time()))
                conn.execute('DELETE FROM events WHERE campaign_id=? AND id NOT IN (SELECT id FROM events WHERE campaign_id=? ORDER BY id DESC LIMIT 1000)', (cid, cid))
            return True
        except sqlite3.OperationalError as error:
            if not sqlite_lock_error(error):
                raise
            return False

    def clear_events(self, cid):
        self.get(cid)
        with self.db() as conn:
            # Keep a marker above the old global cursor so SSE IDs never rewind.
            marker = conn.execute("INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)",
                                  (cid, '', time.time())).lastrowid
            conn.execute('INSERT OR REPLACE INTO log_clears VALUES(?,?)', (cid, marker))
            conn.execute('DELETE FROM events WHERE campaign_id=? AND id<?', (cid, marker))
        return marker

    def event_once(self, cid, message):
        """Avoid filling the history with the same cooldown notice every loop."""
        try:
            with self.db(timeout=.75) as conn:
                previous = conn.execute('SELECT message FROM events WHERE campaign_id=? ORDER BY id DESC LIMIT 1', (cid,)).fetchone()
                if not previous or previous['message'] != message[:1000]:
                    conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)', (cid, message[:1000], time.time()))
            return True
        except sqlite3.OperationalError as error:
            if not sqlite_lock_error(error):
                raise
            return False

    def event_recent(self, cid, message, seconds=300):
        """Record a waiting state at most once in a short interval."""
        try:
            with self.db(timeout=.75) as conn:
                exists = conn.execute(
                    'SELECT 1 FROM events WHERE campaign_id=? AND message=? AND created>=? LIMIT 1',
                    (cid, message[:1000], time.time() - seconds)
                ).fetchone()
                if not exists:
                    conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)', (cid, message[:1000], time.time()))
            return True
        except sqlite3.OperationalError as error:
            if not sqlite_lock_error(error):
                raise
            return False

    def group_wait_event(self, cid, slot, reason):
        """Record a group's wait diagnosis when the reason changes."""
        prefix = f'Grupo {slot}: aguardando porque '
        message = (prefix + reason + '.')[:1000]
        try:
            with self.db(timeout=.75) as conn:
                conn.execute('''
                    INSERT INTO events(campaign_id,message,created)
                    SELECT ?,?,? WHERE ? IS NOT (
                        SELECT message FROM events WHERE campaign_id=? AND message GLOB ?
                        ORDER BY id DESC LIMIT 1
                    )
                ''', (cid, message, time.time(), message, cid, prefix + '*'))
            return True
        except sqlite3.OperationalError as error:
            if not sqlite_lock_error(error):
                raise
            return False

    def get(self, cid):
        with self.db() as conn:
            row = conn.execute('SELECT * FROM campaigns WHERE id=?', (cid,)).fetchone()
            if not row:
                raise ValueError('Tarefa não encontrada')
            result = dict(row)
            result['settings'] = json.loads(result['settings'])
            return result

    def state(self, cid, status, error=''):
        with self.db() as conn:
            conn.execute('UPDATE campaigns SET status=?,error=? WHERE id=?', (status, error[:1000], cid))

    def prepare_start(self, cid):
        """Reinicia grupos em revisão ao iniciar manualmente a tarefa."""
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            campaign = conn.execute('SELECT * FROM campaigns WHERE id=?', (cid,)).fetchone()
            if not campaign:
                raise ValueError('Tarefa não encontrada')
            conn.execute("UPDATE deliveries SET status='unknown',error='Tentativa anterior interrompida; aguardando reconciliação, sem reenvio automático.' WHERE campaign_id=? AND status='sending'", (cid,))
            settings = json.loads(campaign['settings'])
            session_limit = max(1, len(set(settings.get('sessions', []))))
            # Old releases stopped reference retries after only three accounts.
            # Reopen those contacts when this task has more selected sessions.
            conn.execute('''UPDATE deliveries SET status='retry',error='Retomada: outras sessões selecionadas ainda podem resolver esta referência.'
                            WHERE campaign_id=? AND status='unresolved'
                              AND (SELECT count(*) FROM delivery_reference_failures failure
                                   WHERE failure.delivery_id=deliveries.id) > 0
                              AND (SELECT count(*) FROM delivery_reference_failures failure
                                   WHERE failure.delivery_id=deliveries.id) < ?''', (cid, session_limit))
            conn.execute('''UPDATE deliveries SET status='failed',error='Referência inválida após todas as sessões: contato removido da base ativa desta tarefa.'
                            WHERE campaign_id=? AND status='unresolved'
                              AND (SELECT count(*) FROM delivery_reference_failures failure
                                   WHERE failure.delivery_id=deliveries.id) >= ?''', (cid, session_limit))
            conn.execute("""INSERT OR IGNORE INTO campaign_lead_exclusions(campaign_id,lead_id,reason,created)
                            SELECT campaign_id,lead_id,'LeadReferenceExhausted',?
                            FROM deliveries WHERE campaign_id=? AND status='failed'
                              AND error LIKE 'Referência inválida após % sessões:%'""",
                         (time.time(), cid))
            if len(settings.get('sessions', [])) > 1 and not settings.get('parallel_sessions'):
                settings['parallel_sessions'] = True
                conn.execute('UPDATE campaigns SET settings=? WHERE id=?', (json.dumps(settings), cid))
                conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)', (cid, 'Multi-sessão ativado: todas as contas disponíveis trabalharão em paralelo no mesmo grupo, com uma tentativa por sessão de cada vez.', time.time()))
            groups = conn.execute('SELECT * FROM groups WHERE campaign_id=? AND current=1', (cid,)).fetchall()
            recovered = 0
            for group in groups:
                if group['status'] != 'error':
                    continue
                deletion = conn.execute('SELECT status FROM group_deletions WHERE group_id=?', (group['id'],)).fetchone()
                if deletion and deletion['status'] in {'pending', 'unknown'}:
                    # A exclusão pode ter sido efetivada no Telegram; nunca a
                    # reinicie automaticamente para não criar um duplicado.
                    continue
                if group['channel_id'] and group['access_hash'] and group['creator']:
                    # These groups already exist. An error while reading the
                    # Telegram response can happen before the share link is
                    # saved. The persisted identity is sufficient to retry it.
                    until = group['warm_until']
                    if settings['warming'] and not until:
                        until = time.time() + settings['warm_days'] * 86400
                    status = 'warming' if settings['warming'] and until > time.time() else 'ready'
                    conn.execute("UPDATE groups SET status=?,error='',warm_until=? WHERE id=?", (status, until, group['id']))
                    for delivery in conn.execute("SELECT id,error FROM deliveries WHERE group_id=? AND status='unknown'", (group['id'],)).fetchall():
                        if expired_group_invite(delivery['error']):
                            conn.execute("UPDATE deliveries SET status='retry' WHERE id=?", (delivery['id'],))
                elif group['reference'] and not group['channel_id']:
                    # Re-resolve the existing invite; never create a new group.
                    conn.execute("UPDATE groups SET status='pending',error='' WHERE id=?", (group['id'],))
                else:
                    # The creation did not yield a reusable group yet. A new
                    # manual start is an explicit request to attempt it again.
                    conn.execute("UPDATE groups SET status='pending',error='' WHERE id=?", (group['id'],))
                recovered += 1
            runnable = conn.execute("SELECT count(*) FROM groups WHERE campaign_id=? AND current=1 AND status IN ('pending','warming','ready')", (cid,)).fetchone()[0]
            if not runnable:
                raise ValueError('Nenhum grupo disponível para iniciar. Abra os detalhes dos grupos e resolva os erros ou vincule um grupo substituto.')
            conn.execute("UPDATE campaigns SET started_at=CASE WHEN status='running' THEN started_at ELSE ? END,status='running',error='' WHERE id=?", (time.time(), cid))
            if recovered:
                conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)',
                             (cid, f'{recovered} grupo(s) recuperado(s). Histórico de leads e cotas preservados.', time.time()))

    def validated_settings(self, payload, session_names):
        name = str(payload.get('name') or '').strip()[:100]
        if not name or not session_names:
            raise ValueError('Informe o nome e selecione pelo menos uma sessão')
        count = integer(payload.get('count', 10), 'Quantidade de grupos', high=30)
        limit = integer(payload.get('daily_limit', 25), 'Limite diário')
        messages = [str(line).strip()[:4000] for line in str(payload.get('messages', '')).splitlines() if line.strip()]
        warming = payload.get('warming') is True
        images = payload.get('images', [])
        if not isinstance(images, list) or len(images) > 30:
            raise ValueError('Selecione até 30 imagens')
        for image in images:
            if not isinstance(image, str) or not re.fullmatch(r'[a-f0-9]{32}\.(jpg|png|webp)', image) or not os.path.isfile(os.path.join(os.path.dirname(self.path), 'campaign_media', image)):
                raise ValueError('Imagem indisponível. Selecione novamente o arquivo')
        group_image = payload.get('group_image', '')
        group_images = payload.get('group_images', [group_image] if group_image else [])
        if not isinstance(group_images, list) or len(group_images) > 30:
            raise ValueError('Selecione até 30 imagens dos grupos')
        for image in group_images:
            if not isinstance(image, str) or not re.fullmatch(r'[a-f0-9]{32}\.(jpg|png|webp)', image) or not os.path.isfile(os.path.join(os.path.dirname(self.path), 'campaign_media', image)):
                raise ValueError('Imagem do grupo indisponível. Selecione novamente o arquivo')
        group_image = group_images[0] if group_images else ''
        descriptions = payload.get('descriptions', [])
        if not isinstance(descriptions, list) or len(descriptions) > 30 or any(not isinstance(item, str) for item in descriptions):
            raise ValueError('Use até 30 descrições de grupos')
        descriptions = [item.strip()[:255] for item in descriptions if item.strip()]
        if warming and not messages and not images:
            raise ValueError('Adicione frases ou imagens para habilitar o aquecimento')
        delay_min = integer(payload.get('delay_min', payload.get('delay', 60)), 'Intervalo mínimo (segundos)', low=1, high=3600)
        delay_max = integer(payload.get('delay_max', payload.get('delay', delay_min)), 'Intervalo máximo (segundos)', low=1, high=3600)
        if delay_max < delay_min:
            raise ValueError('O intervalo máximo deve ser maior ou igual ao mínimo')
        settings = {
            'admin_usernames': admin_usernames(payload.get('admin_usernames', payload.get('admin_username'))),
            'sessions': list(dict.fromkeys(session_names)), 'warming': warming, 'messages': messages[:1000], 'images': images,
            'group_image': group_image, 'group_images': group_images, 'descriptions': descriptions,
            'warm_days': integer(payload.get('warm_days', 1), 'Dias de aquecimento', high=90),
            'warm_interval': integer(payload.get('warm_interval', 60), 'Intervalo de mensagens (minutos)', high=1440),
            'delay': delay_min, 'delay_min': delay_min, 'delay_max': delay_max,
            'dedup': 'group' if payload.get('dedup') == 'group' else 'task',
            'limit_scope': 'task' if payload.get('limit_scope') == 'task' else 'group',
            'daily_limit': limit,
            'parallel_sessions': len(set(session_names)) > 1,
        }
        return name, count, limit, settings

    def create(self, payload, session_names, lead_upload=None):
        raw_names = payload.get('group_names', '')
        if not isinstance(raw_names, (str, list)):
            raise ValueError('Informe uma lista de nomes, um por linha')
        lines = raw_names.splitlines() if isinstance(raw_names, str) else raw_names
        if any(not isinstance(line, str) for line in lines):
            raise ValueError('Os nomes dos grupos devem ser textos')
        names = [line.strip().lstrip('\ufeff').strip() for line in lines if line.strip().lstrip('\ufeff').strip()]
        if len(names) > 30 or any(len(title) > 100 or '\n' in title or '\r' in title for title in names):
            raise ValueError('Use até 30 nomes, com no máximo 100 caracteres cada, um por linha')
        if names:
            payload = {**payload, 'count': len(names)}
        name, count, limit, settings = self.validated_settings(payload, session_names)
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            cid = conn.execute('INSERT INTO campaigns(name,settings,created) VALUES(?,?,?)', (name, json.dumps(settings), time.time())).lastrowid
            for slot in range(1, count + 1):
                conn.execute('INSERT INTO groups(campaign_id,slot,title,daily_limit) VALUES(?,?,?,?)', (cid, slot, names[slot - 1] if names else f'{name} {slot:02}', limit))
            if lead_upload:
                self.import_leads(*lead_upload, cid=cid, conn=conn)
        return cid

    def edit(self, cid, payload, session_names, lead_upload=None):
        name, count, limit, settings = self.validated_settings(payload, session_names)
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = conn.execute('SELECT * FROM campaigns WHERE id=?', (cid,)).fetchone()
            if not task:
                raise ValueError('Tarefa não encontrada')
            if task['status'] == 'running':
                raise ValueError('Pause a tarefa antes de editar')
            previous = json.loads(task['settings'])
            groups = conn.execute('SELECT * FROM groups WHERE campaign_id=? AND current=1', (cid,)).fetchall()
            if count != len(groups):
                raise ValueError('A quantidade de grupos não pode ser alterada nesta tarefa')
            if settings['dedup'] != previous['dedup'] and conn.execute('SELECT 1 FROM deliveries WHERE campaign_id=? LIMIT 1', (cid,)).fetchone():
                raise ValueError('A distribuição não pode mudar após o início das adições')
            conn.execute('UPDATE campaigns SET name=?,settings=? WHERE id=?', (name, json.dumps(settings), cid))
            if limit != previous['daily_limit']:
                conn.execute('UPDATE groups SET daily_limit=? WHERE campaign_id=? AND current=1', (limit, cid))
            if not settings['warming']:
                conn.execute("UPDATE groups SET status='ready',warm_until=0 WHERE campaign_id=? AND current=1 AND status='warming'", (cid,))
            conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)', (cid, 'Configurações da tarefa atualizadas.', time.time()))
            if lead_upload:
                self.import_leads(*lead_upload, cid=cid, mode=payload.get('import_mode', 'append'), conn=conn)

    def delete(self, cid):
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = conn.execute('SELECT status FROM campaigns WHERE id=?', (cid,)).fetchone()
            if not task:
                raise ValueError('Tarefa não encontrada')
            if task['status'] == 'running':
                raise ValueError('Pause a tarefa antes de excluir')
            for table in ('deliveries', 'events', 'log_clears', 'groups'):
                conn.execute(f'DELETE FROM {table} WHERE campaign_id=?', (cid,))
            conn.execute('DELETE FROM campaigns WHERE id=?', (cid,))

    def groups(self, cid):
        with self.db() as conn:
            groups = [dict(row) for row in conn.execute('SELECT * FROM groups WHERE campaign_id=? AND current=1 ORDER BY slot', (cid,))]
            settings = self.get(cid)['settings']
            for group in groups:
                cycle, expires = self.quota_cycle(conn, cid, group['slot'] if settings['limit_scope'] == 'group' else 0)
                group['quota_resets_at'] = expires
                group['review_label'] = 'Revisar acesso' if group['error'].startswith('[ACESSO]') else 'Revisar operação'
                if group['status'] == 'error' and session_auth_error(group['error']) is not None:
                    status = ('warming' if group['warm_until'] > time.time() else 'ready') if group['channel_id'] else 'pending'
                    conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)', (cid, f"Grupo {group['slot']}: corrigida classificação anterior de falha da sessão; nenhuma queda do grupo foi comprovada. Motivo anterior: {group['error'][:500]}", time.time()))
                    conn.execute("UPDATE groups SET status=?,error='' WHERE id=?", (status, group['id']))
                    group.update(status=status, error='')
                if group['status'] == 'error' and group['error'].startswith('[CONFIRMACAO_PENDENTE]'):
                    conn.execute("UPDATE groups SET status='ready',error='' WHERE id=?", (group['id'],))
                    group.update(status='ready', error='')
                if (group['status'] == 'error'
                        and group['error'].startswith('[OPERACAO] OperationalError:')
                        and sqlite_lock_error(sqlite3.OperationalError(group['error'].split(':', 1)[1].strip()))
                        and (group['channel_id'] or group['reference'])):
                    status = ('warming' if group['warm_until'] > time.time() else 'ready') if group['channel_id'] else 'pending'
                    updated = conn.execute("UPDATE groups SET status=?,error='' WHERE id=? AND status='error' AND error=?", (status, group['id'], group['error']))
                    if updated.rowcount:
                        conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)',
                                     (cid, f"Grupo {group['slot']}: retomada após bloqueio temporário do banco SQLite. O grupo existente foi preservado.", time.time()))
                        group.update(status=status, error='')
                usage = conn.execute("SELECT sum(status IN ('added','sending')),sum(status='added') FROM deliveries WHERE campaign_id=? AND slot=? AND day=? AND status IN ('added','sending')", (cid, group['slot'], cycle)).fetchone()
                group['today'] = usage[0] or 0
                group['today_added'] = usage[1] or 0
                group['unconfirmed'] = conn.execute("SELECT count(*) FROM deliveries WHERE group_id=? AND status='unknown'", (group['id'],)).fetchone()[0]
                row = conn.execute('SELECT username,user_id,status,updated FROM ownership_transfers WHERE group_id=?', (group['id'],)).fetchone()
                group['ownership'] = dict(row) if row else None
                row = conn.execute('SELECT status FROM group_deletions WHERE group_id=?', (group['id'],)).fetchone()
                group['deletion_status'] = row['status'] if row else None
                row = conn.execute('SELECT count,updated,error FROM group_member_counts WHERE group_id=?', (group['id'],)).fetchone()
                group['members'] = dict(row) if row else {'count': None, 'updated': 0, 'error': ''}
            return groups

    async def refresh_member_count(self, group, gateway):
        # Reserve the refresh in SQLite so button clicks and the worker do not duplicate requests.
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT next_check FROM group_member_counts WHERE group_id=?', (group['id'],)).fetchone()
            if row and row['next_check'] > time.time():
                return
            conn.execute('INSERT INTO group_member_counts(group_id,next_check) VALUES(?,?) ON CONFLICT(group_id) DO UPDATE SET next_check=excluded.next_check', (group['id'], time.time() + 60))
        try:
            count = await asyncio.wait_for(gateway.member_count(group), timeout=20)
            with self.db() as conn:
                conn.execute("UPDATE group_member_counts SET count=?,updated=?,error='' WHERE group_id=?", (count, time.time(), group['id']))
        except Exception as error:
            if transient_request(error) and not sqlite_lock_error(error):
                place_session_on_wait(os.path.dirname(self.path), group.get('creator'), error,
                                      seconds_override=30)
            if isinstance(error, GroupAccessError) or type(error).__name__ in {
                'ChannelPrivateError', 'ChannelInvalidError', 'ChatIdInvalidError',
                'ChatForbiddenError', 'UserBannedInChannelError', 'ChatAdminRequiredError'}:
                message = f'[ACESSO] Grupo indisponível para a sessão responsável ({type(error).__name__}). Verifique o Telegram ou substitua o grupo.'
                self.group_update(group['id'], status='error', error=message)
                self.event_recent(group['campaign_id'], f"Grupo {group['slot']}: {message}")
            seconds = max(60, int(getattr(error, 'seconds', 0) or 0))
            message = f'Telegram pediu uma espera de {seconds} segundos.' if type(error).__name__ == 'FloodWaitError' else 'Não foi possível consultar agora. A última contagem foi mantida.'
            with self.db() as conn:
                conn.execute('UPDATE group_member_counts SET error=?,next_check=? WHERE group_id=?', (message, time.time() + seconds, group['id']))

    def begin_group_deletion(self, cid, gid):
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = conn.execute('SELECT status FROM campaigns WHERE id=?', (cid,)).fetchone()
            group = conn.execute('SELECT * FROM groups WHERE id=? AND campaign_id=? AND current=1', (gid, cid)).fetchone()
            if not group or not task or task['status'] == 'running':
                raise ValueError('Pause a tarefa e selecione um grupo disponível para excluir.')
            previous = conn.execute('SELECT * FROM group_deletions WHERE group_id=?', (gid,)).fetchone()
            if previous and previous['status'] == 'pending':
                raise ValueError('Já existe uma exclusão em andamento para este grupo.')
            status = previous['previous_status'] if previous and previous['status'] == 'unknown' else group['status']
            error = previous['previous_error'] if previous and previous['status'] == 'unknown' else group['error']
            conn.execute('INSERT OR REPLACE INTO group_deletions VALUES(?,?,?,?,?)', (gid, 'pending', status, error, time.time()))
            conn.execute("UPDATE groups SET status='error',error='Exclusão no Telegram em andamento.' WHERE id=?", (gid,))

    def finish_group_deletion(self, cid, gid, status):
        if status not in {'confirmed', 'failed', 'unknown'}:
            raise ValueError('Status de exclusão inválido')
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            attempt = conn.execute('SELECT * FROM group_deletions WHERE group_id=?', (gid,)).fetchone()
            group = conn.execute('SELECT * FROM groups WHERE id=? AND campaign_id=?', (gid, cid)).fetchone()
            if not attempt or not group:
                raise ValueError('Exclusão não encontrada')
            conn.execute('UPDATE group_deletions SET status=?,updated=? WHERE group_id=?', (status, time.time(), gid))
            if status == 'confirmed':
                # Retain delivery history and lead reservations, but never recreate this slot.
                conn.execute("UPDATE groups SET current=0,status='deleted',error='' WHERE id=?", (gid,))
                conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)',
                             (cid, f"Grupo {group['slot']} ({group['title']}): excluído do Telegram e removido do painel.", time.time()))
            elif status == 'failed':
                conn.execute('UPDATE groups SET status=?,error=? WHERE id=?', (attempt['previous_status'], attempt['previous_error'], gid))
            else:
                conn.execute("UPDATE groups SET status='error',error='Exclusão sem confirmação do Telegram. Confira o grupo antes de tentar excluir novamente.' WHERE id=?", (gid,))

    def ownership(self, gid):
        with self.db() as conn:
            row = conn.execute('SELECT * FROM ownership_transfers WHERE group_id=?', (gid,)).fetchone()
            return dict(row) if row else None

    def begin_ownership(self, gid, username, user_id, access_hash):
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            previous = conn.execute('SELECT status FROM ownership_transfers WHERE group_id=?', (gid,)).fetchone()
            if previous and previous['status'] != 'failed':
                raise ValueError('Já existe uma transferência registrada. Consulte o resultado antes de continuar.')
            conn.execute('INSERT OR REPLACE INTO ownership_transfers VALUES(?,?,?,?,?,?)',
                         (gid, username, str(user_id), str(access_hash), 'pending', time.time()))

    def finish_ownership(self, gid, status):
        if status not in {'confirmed', 'failed', 'unknown'}:
            raise ValueError('Status de transferência inválido')
        with self.db() as conn:
            conn.execute('UPDATE ownership_transfers SET status=?,updated=? WHERE group_id=?', (status, time.time(), gid))

    def group_update(self, gid, **values):
        allowed = {'status', 'channel_id', 'access_hash', 'creator', 'invite', 'warm_until', 'next_message', 'message_index', 'error'}
        if not values or not set(values) <= allowed:
            raise ValueError('Campos inválidos')
        with self.db() as conn:
            conn.execute('UPDATE groups SET ' + ','.join(f'{key}=?' for key in values) + ' WHERE id=?', (*values.values(), gid))

    def edit_group(self, cid, gid, payload):
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            campaign = conn.execute('SELECT * FROM campaigns WHERE id=?', (cid,)).fetchone()
            group = conn.execute('SELECT * FROM groups WHERE id=? AND campaign_id=? AND current=1', (gid, cid)).fetchone()
            if not campaign or not group:
                raise ValueError('Grupo não encontrado nesta tarefa')
            if campaign['status'] == 'running':
                raise ValueError('Pause a tarefa antes de editar ou substituir grupos')
            deletion = conn.execute('SELECT status FROM group_deletions WHERE group_id=?', (gid,)).fetchone()
            if deletion and deletion['status'] in {'pending', 'unknown'}:
                raise ValueError('Resolva a exclusão pendente antes de editar ou substituir este grupo.')
            limit = integer(payload.get('daily_limit', group['daily_limit']), 'Limite diário')
            if payload.get('replace'):
                title = str(payload.get('title') or group['title']).strip()[:100]
                reference = str(payload.get('reference') or '').strip()
                if reference and not re.fullmatch(r'(?:https://)?t\.me/(?:\+|joinchat/)?[\w-]+|@[\w]+', reference):
                    raise ValueError('Informe um link t.me ou @username válido')
                conn.execute('UPDATE groups SET current=0 WHERE id=?', (gid,))
                conn.execute('INSERT INTO groups(campaign_id,slot,title,daily_limit,reference) VALUES(?,?,?,?,?)', (cid, group['slot'], title, limit, reference))
            else:
                conn.execute('UPDATE groups SET daily_limit=? WHERE id=?', (limit, gid))
        if payload.get('replace') and payload.get('replacement_reason') == 'banned':
            self.event(cid, f"Grupo da posição {group['slot']} trocado por indicação de banimento. Substituto aguardando criação ou vínculo ao iniciar; histórico de leads e cota diária preservados.")
        else:
            self.event(cid, 'Grupo substituído; histórico de leads e cota diária preservados.' if payload.get('replace') else 'Limite diário atualizado.')

    def _import_json_rows(self, data):
        if not isinstance(data, dict):
            return data
        if 'members' in data or 'leads' in data:
            return data.get('members', data.get('leads'))
        files = data.get('files')
        if not isinstance(files, list) or not files:
            raise ValueError('O JSON deve conter membros, leads ou um índice de extração válido')
        directory = os.path.realpath(os.path.dirname(self.path))
        rows = []
        total_bytes = 0
        for item in files:
            name = item.get('filename') if isinstance(item, dict) else None
            if (not isinstance(name, str) or '/' in name or '\\' in name
                    or not name.startswith(('members_export_grupo_', 'members_export_lote_'))
                    or not name.endswith('.json')):
                raise ValueError('O índice contém um nome de arquivo inválido')
            path = os.path.realpath(os.path.join(directory, name))
            if os.path.dirname(path) != directory or not os.path.isfile(path):
                raise ValueError(f'Arquivo do índice indisponível neste login: {name}. Importe os arquivos de membros no login de origem.')
            total_bytes += os.path.getsize(path)
            if total_bytes > 250 * 1024 * 1024:
                raise ValueError('Os arquivos do índice excedem 250 MB')
            with open(path, encoding='utf-8-sig') as source:
                part = json.load(source)
            members = part.get('members') if isinstance(part, dict) else part
            if not isinstance(members, list):
                raise ValueError(f'Arquivo sem lista de membros: {name}')
            metadata = {key: part.get(key) for key in ('source_group_link', 'source_group_id', 'source_group_access_hash')
                        if isinstance(part, dict) and part.get(key) not in (None, '')}
            rows.extend({**metadata, **row} if isinstance(row, dict) else row for row in members)
        return rows

    def import_leads(self, filename, raw, cid=None, mode='replace', conn=None):
        if mode not in ('append', 'replace'):
            raise ValueError('Escolha adicionar ou substituir os leads')
        if len(raw) > 25 * 1024 * 1024:
            raise ValueError('O arquivo deve ter até 25 MB')
        text = raw.decode('utf-8-sig')
        if filename.lower().endswith('.json'):
            data = json.loads(text)
            rows = self._import_json_rows(data)
            if not isinstance(rows, list):
                raise ValueError('O JSON deve conter uma lista de membros ou leads')
        elif filename.lower().endswith('.csv'):
            rows = list(csv.DictReader(io.StringIO(text)))
        elif filename.lower().endswith('.txt'):
            rows = [{'username': line.strip()} for line in text.splitlines() if line.strip()]
        else:
            raise ValueError('Use JSON, CSV ou TXT (um @username por linha)')
        source_metadata = {key: data.get(key) for key in ('source_group_link', 'source_group_id', 'source_group_access_hash')
                           if filename.lower().endswith('.json') and isinstance(data, dict) and data.get(key) not in (None, '')}
        stats = {'added': 0, 'duplicates': 0, 'invalid': 0, 'read': len(rows)}
        selected = set()
        with (self.db() if conn is None else nullcontext(conn)) as conn:
            if not conn.in_transaction:
                conn.execute('BEGIN IMMEDIATE')
            if cid is not None and not conn.execute('SELECT 1 FROM campaigns WHERE id=?', (cid,)).fetchone():
                raise ValueError('Tarefa não encontrada')
            existing = {row['lead_id'] for row in conn.execute(
                'SELECT DISTINCT COALESCE(l.canonical_id,l.id) AS lead_id FROM campaign_leads cl JOIN leads l ON l.id=cl.lead_id WHERE cl.campaign_id=?',
                (cid,))} if cid is not None and mode == 'append' else set()
            for row in rows:
                if not isinstance(row, dict):
                    stats['invalid'] += 1
                    continue
                row = {**source_metadata, **{key: value for key, value in row.items() if value not in (None, '') or key not in source_metadata}}
                uid = str(row.get('id') or '').strip()
                username = str(row.get('username') or '').strip().removeprefix('https://t.me/').lstrip('@').lower()
                phone = re.sub(r'\D', '', str(row.get('phone') or ''))
                aliases = []
                if uid.isdigit():
                    aliases.append('id:' + uid)
                if re.fullmatch(r'[a-z][a-z0-9_]{3,31}', username):
                    aliases.append('user:' + username)
                else:
                    username = ''
                if 7 <= len(phone) <= 15:
                    aliases.append('phone:' + phone)
                else:
                    phone = ''
                if not aliases:
                    stats['invalid'] += 1
                    continue
                known = {item['lead_id'] for item in conn.execute('SELECT lead_id FROM aliases WHERE alias IN (' + ','.join('?' * len(aliases)) + ')', aliases)}
                if known:
                    lead_id = min(known)
                    # An enriched import can connect a previous ID-only row to a
                    # username-only row. Keep both histories, but consume them as
                    # one identity in every campaign from now on.
                    if len(known) > 1:
                        placeholders = ','.join('?' * len(known))
                        conn.execute(f'UPDATE leads SET canonical_id=? WHERE (id IN ({placeholders}) OR canonical_id IN ({placeholders})) AND id<>?', (lead_id, *known, *known, lead_id))
                        conn.execute(f'UPDATE aliases SET lead_id=? WHERE lead_id IN ({placeholders})', (lead_id, *known))
                    for alias in aliases:
                        conn.execute('INSERT OR IGNORE INTO aliases VALUES(?,?)', (alias, lead_id))
                    current = json.loads(conn.execute('SELECT payload FROM leads WHERE id=?', (lead_id,)).fetchone()[0])
                    current.update({key: value for key, value in dict(row, username=username, phone=phone).items() if value not in (None, '')})
                    conn.execute('UPDATE leads SET payload=? WHERE id=?', (json.dumps(current), lead_id))
                    stats['duplicates' if cid is None or lead_id in selected or lead_id in existing else 'added'] += 1
                    selected.add(lead_id)
                    continue
                payload = dict(row, username=username, phone=phone)
                lead_id = conn.execute('INSERT INTO leads(payload,created) VALUES(?,?)', (json.dumps(payload), time.time())).lastrowid
                for alias in aliases:
                    conn.execute('INSERT INTO aliases VALUES(?,?)', (alias, lead_id))
                stats['added'] += 1
                selected.add(lead_id)
            if cid is not None:
                if not selected:
                    raise ValueError('O arquivo não contém contatos válidos. A lista anterior foi mantida.')
                placeholders = ','.join('?' * len(selected))
                conn.execute(f"DELETE FROM campaign_lead_exclusions WHERE campaign_id=? AND reason='LeadReferenceExhausted' AND lead_id IN ({placeholders})",
                             (cid, *selected))
                conn.execute(f"UPDATE deliveries SET status='retry',error='Contato reimportado; referência será testada novamente.' WHERE campaign_id=? AND status='failed' AND lead_id IN ({placeholders}) AND error LIKE 'Referência inválida após % sessões:%'",
                             (cid, *selected))
                conn.execute(f"DELETE FROM delivery_reference_failures WHERE delivery_id IN (SELECT id FROM deliveries WHERE campaign_id=? AND lead_id IN ({placeholders}) AND status='retry')",
                             (cid, *selected))
                conn.execute("DELETE FROM delivery_reference_failures WHERE delivery_id IN (SELECT id FROM deliveries WHERE campaign_id=? AND status IN ('retry','unresolved'))", (cid,))
                conn.execute("UPDATE deliveries SET status='retry' WHERE campaign_id=? AND status='unresolved'", (cid,))
                if mode == 'replace':
                    conn.execute('DELETE FROM campaign_leads WHERE campaign_id=?', (cid,))
                conn.executemany('INSERT OR IGNORE INTO campaign_leads VALUES(?,?)', [(cid, lead_id) for lead_id in selected])
                conn.execute('INSERT OR REPLACE INTO campaign_sources VALUES(?,?,?)', (cid, os.path.basename(filename.replace('\\', '/'))[:255], time.time()))
                stats['task_total'] = self._lead_count(conn, cid)
                message = (f"Importação {os.path.basename(filename)}: {stats['read']} registros lidos; "
                           f"{stats['added']} leads incluídos; {stats['duplicates']} repetidos; "
                           f"{stats['invalid']} inválidos. Total na tarefa: {stats['task_total']} leads únicos.")
                conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)', (cid, message[:1000], time.time()))
        return stats

    @staticmethod
    def _lead_count(conn, cid):
        return conn.execute(
            'SELECT count(DISTINCT COALESCE(l.canonical_id,l.id)) FROM campaign_leads cl JOIN leads l ON l.id=cl.lead_id WHERE cl.campaign_id=?',
            (cid,)
        ).fetchone()[0]

    def lead_count(self, cid):
        with self.db() as conn:
            return self._lead_count(conn, cid)

    @staticmethod
    def _lead_progress(conn, cid):
        settings = json.loads(conn.execute('SELECT settings FROM campaigns WHERE id=?', (cid,)).fetchone()[0])
        per_group = settings.get('dedup') == 'group'
        targets = conn.execute('SELECT count(*) FROM groups WHERE campaign_id=? AND current=1', (cid,)).fetchone()[0]
        total = CampaignStore._lead_count(conn, cid)
        completed = conn.execute(f'''
            SELECT count(*) FROM (
                SELECT COALESCE(l.canonical_id,l.id) AS id
                FROM deliveries d JOIN leads l ON l.id=d.lead_id
                WHERE d.campaign_id=? AND d.status='added'
                  AND {DELIVERY_CONTACT_SELECTED}
                  AND (?=0 OR EXISTS (
                      SELECT 1 FROM groups g WHERE g.campaign_id=d.campaign_id
                      AND g.current=1 AND g.slot=d.scope))
                GROUP BY COALESCE(l.canonical_id,l.id)
                HAVING count(DISTINCT d.scope)>=?
            )
        ''', (cid, int(per_group), max(1, targets) if per_group else 1)).fetchone()[0]
        return {'total': total, 'completed': completed, 'remaining': max(0, total - completed),
                'mode': 'all_groups' if per_group else 'one_group'}

    def current_base_exhausted(self, cid, session_names, ignore_unknown=False):
        """Whether every currently selected identity is terminal in each runnable scope."""
        task = self.get(cid)
        groups = self.groups(cid)
        if any(group['status'] in {'pending', 'warming'} for group in groups):
            return False
        ready = [group for group in groups if group['status'] == 'ready']
        if not ready:
            return False
        settings = task['settings']
        if settings['limit_scope'] == 'group':
            ready = [group for group in ready if group['today_added'] < group['daily_limit']]
        elif sum(group['today_added'] for group in ready) >= settings['daily_limit']:
            return False
        if not ready:
            return False

        with self.db() as conn:
            conn.execute('CREATE TEMP TABLE exhausted_selected(id INTEGER PRIMARY KEY)')
            conn.execute('''INSERT OR IGNORE INTO exhausted_selected
                            SELECT COALESCE(lead.canonical_id,lead.id)
                            FROM campaign_leads link JOIN leads lead ON lead.id=link.lead_id
                            WHERE link.campaign_id=?''', (cid,))
            conn.execute('CREATE TEMP TABLE exhausted_excluded(id INTEGER PRIMARY KEY)')
            conn.execute('''INSERT OR IGNORE INTO exhausted_excluded
                            SELECT COALESCE(lead.canonical_id,lead.id)
                            FROM campaign_lead_exclusions exclusion
                            JOIN leads lead ON lead.id=exclusion.lead_id
                            WHERE exclusion.campaign_id=?''', (cid,))
            conn.execute('CREATE TEMP TABLE exhausted_sessions(name TEXT PRIMARY KEY)')
            conn.executemany('INSERT OR IGNORE INTO exhausted_sessions VALUES(?)',
                             [(name,) for name in session_names])
            conn.execute('CREATE TEMP TABLE exhausted_used(id INTEGER PRIMARY KEY)')

            checked_scopes = set()
            for group in ready:
                scope = group['slot'] if settings['dedup'] == 'group' else 0
                if scope in checked_scopes:
                    continue
                checked_scopes.add(scope)
                conn.execute('DELETE FROM exhausted_used')
                conn.execute('''INSERT OR IGNORE INTO exhausted_used
                                SELECT COALESCE(lead.canonical_id,lead.id)
                                FROM deliveries delivery JOIN leads lead ON lead.id=delivery.lead_id
                                WHERE delivery.campaign_id=? AND delivery.scope=?''', (cid, scope))
                untried = conn.execute('''
                    SELECT 1 FROM exhausted_selected selected
                    LEFT JOIN exhausted_excluded excluded ON excluded.id=selected.id
                    LEFT JOIN exhausted_used used ON used.id=selected.id
                    WHERE excluded.id IS NULL AND used.id IS NULL LIMIT 1
                ''').fetchone()
                if untried:
                    return False
                unknown = conn.execute('''
                    SELECT 1 FROM deliveries delivery
                    JOIN leads lead ON lead.id=delivery.lead_id
                    JOIN exhausted_selected selected ON selected.id=COALESCE(lead.canonical_id,lead.id)
                    LEFT JOIN exhausted_excluded excluded ON excluded.id=selected.id
                    WHERE delivery.campaign_id=? AND delivery.scope=?
                      AND delivery.status='unknown' AND excluded.id IS NULL LIMIT 1
                ''', (cid, scope)).fetchone()
                if unknown and not ignore_unknown:
                    return False
                retry = conn.execute('''
                    SELECT 1 FROM deliveries delivery
                    JOIN leads lead ON lead.id=delivery.lead_id
                    JOIN exhausted_selected selected
                      ON selected.id=COALESCE(lead.canonical_id,lead.id)
                    LEFT JOIN exhausted_excluded excluded ON excluded.id=selected.id
                    WHERE delivery.campaign_id=? AND delivery.scope=?
                      AND delivery.status IN ('retry','unresolved') AND excluded.id IS NULL
                      AND (delivery.status='retry' OR EXISTS (
                          SELECT 1 FROM delivery_reference_failures attempted
                          WHERE attempted.delivery_id=delivery.id
                      ))
                      AND (SELECT count(*) FROM delivery_reference_failures failure
                           WHERE failure.delivery_id=delivery.id) < ?
                      AND EXISTS (
                          SELECT 1 FROM exhausted_sessions configured
                          WHERE NOT EXISTS (
                              SELECT 1 FROM delivery_reference_failures attempted
                              WHERE attempted.delivery_id=delivery.id
                                AND attempted.session_name=configured.name
                          )
                      ) LIMIT 1
                ''', (cid, scope, max(1, len(set(session_names))))).fetchone()
                if retry:
                    return False
        return True

    @staticmethod
    def _delivery_counts(conn, cid):
        return dict(conn.execute(f"""
            SELECT d.status,count(*)
            FROM deliveries d JOIN leads l ON l.id=d.lead_id
            WHERE d.campaign_id=? AND {DELIVERY_CONTACT_SELECTED}
            GROUP BY d.status
        """, (cid,)))

    def export_leads(self, cid):
        """Export only this task's selected identities, without delivery/session data."""
        self.get(cid)
        with self.db() as conn:
            rows = conn.execute(
                """SELECT DISTINCT canonical.id,canonical.payload FROM campaign_leads cl
                   JOIN leads selected ON selected.id=cl.lead_id
                   JOIN leads canonical ON canonical.id=COALESCE(selected.canonical_id,selected.id)
                   WHERE cl.campaign_id=? AND NOT EXISTS (
                       SELECT 1 FROM campaign_lead_exclusions e JOIN leads excluded ON excluded.id=e.lead_id
                       WHERE e.campaign_id=cl.campaign_id
                       AND COALESCE(excluded.canonical_id,excluded.id)=canonical.id
                   ) ORDER BY canonical.id""", (cid,)).fetchall()
            return [json.loads(row['payload']) for row in rows]

    def claim(self, cid, gid, diagnose=False, session_name=None, blocked_sources=()):
        """Reserve before network I/O: uncertain results are never resent automatically."""
        def result(delivery, reason=''):
            return (delivery, reason) if diagnose else delivery
        with self.db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            campaign = conn.execute('SELECT * FROM campaigns WHERE id=?', (cid,)).fetchone()
            group = conn.execute('SELECT * FROM groups WHERE id=? AND campaign_id=? AND current=1', (gid, cid)).fetchone()
            if not campaign or campaign['status'] != 'running' or not group or group['status'] != 'ready':
                return result(None, 'o grupo não está pronto para receber leads')
            settings = json.loads(campaign['settings'])
            session_limit = max(1, len(set(settings.get('sessions', []))))
            scope = group['slot'] if settings['dedup'] == 'group' else 0
            day, _ = self.quota_cycle(conn, cid, group['slot'] if settings['limit_scope'] == 'group' else 0, create=True)
            params = [cid, day]
            slot_sql = ''
            limit = settings['daily_limit']
            if settings['limit_scope'] == 'group':
                slot_sql = ' AND slot=?'
                params.append(group['slot'])
                limit = group['daily_limit']
            usage = conn.execute("SELECT COALESCE(sum(status IN ('added','sending')),0) AS used,sum(status='added') AS added,sum(status='sending') AS sending,sum(status='unknown') AS unknown FROM deliveries WHERE campaign_id=? AND day=? AND status IN ('sending','added','unknown')" + slot_sql, params).fetchone()
            if usage['used'] >= limit:
                scope_name = 'da tarefa' if settings['limit_scope'] == 'task' else 'deste grupo'
                confirmed = usage['added'] or 0
                if confirmed >= limit:
                    return result(None, f'a meta do ciclo de 24h {scope_name} foi concluída ({confirmed}/{limit} adições confirmadas)')
                return result(None, f'as vagas {scope_name} estão temporariamente reservadas: {confirmed}/{limit} confirmados, {usage["sending"] or 0} em andamento e {usage["unknown"] or 0} sem confirmação. A meta ainda não foi concluída')
            # A retry is only created when Telegram explicitly rejected the
            # account before accepting an invite. It is safe to retain the
            # lead and try it with another selected session.
            # Indexed per-connection sets prevent an O(file * history) scan.
            # Temporary tables disappear with this connection; user data is unchanged.
            conn.execute('CREATE TEMP TABLE claim_blocked_sources(source TEXT PRIMARY KEY)')
            conn.executemany('INSERT OR IGNORE INTO claim_blocked_sources VALUES(?)', [(source,) for source in blocked_sources])
            conn.execute('CREATE TEMP TABLE claim_selected(id INTEGER PRIMARY KEY)')
            conn.execute('INSERT OR IGNORE INTO claim_selected SELECT COALESCE(l.canonical_id,l.id) FROM campaign_leads cl JOIN leads l ON l.id=cl.lead_id WHERE cl.campaign_id=?', (cid,))
            conn.execute('CREATE TEMP TABLE claim_excluded(id INTEGER PRIMARY KEY)')
            conn.execute('INSERT OR IGNORE INTO claim_excluded SELECT COALESCE(l.canonical_id,l.id) FROM campaign_lead_exclusions e JOIN leads l ON l.id=e.lead_id WHERE e.campaign_id=?', (cid,))
            conn.execute('CREATE TEMP TABLE claim_used(id INTEGER PRIMARY KEY)')
            conn.execute('INSERT OR IGNORE INTO claim_used SELECT COALESCE(l.canonical_id,l.id) FROM deliveries d JOIN leads l ON l.id=d.lead_id WHERE d.campaign_id=? AND d.scope=?', (cid, scope))
            conn.execute('CREATE TEMP TABLE claim_ready(id INTEGER PRIMARY KEY)')
            conn.execute('INSERT OR IGNORE INTO claim_ready SELECT lead_id FROM campaign_lead_references WHERE campaign_id=? AND (? IS NULL OR session_name=?)',
                         (cid, session_name, session_name))
            fresh_ready = conn.execute("""
                SELECT l.* FROM claim_ready ready CROSS JOIN claim_selected selected ON selected.id=ready.id
                JOIN leads l ON l.id=ready.id LEFT JOIN claim_excluded excluded ON excluded.id=l.id
                LEFT JOIN claim_used used ON used.id=l.id
                WHERE excluded.id IS NULL AND used.id IS NULL
                  AND NOT EXISTS (SELECT 1 FROM claim_blocked_sources blocked WHERE blocked.source=json_extract(l.payload,'$.source_group_link'))
                ORDER BY l.id LIMIT 1
            """).fetchone()
            now = time.time()
            retry = conn.execute("""
                SELECT d.id,d.lead_id,l.payload,EXISTS (
                    SELECT 1 FROM delivery_session_waits recent
                    WHERE recent.delivery_id=d.id AND recent.retry_at>?
                ) AS recently_deferred
                FROM deliveries d JOIN leads l ON l.id=d.lead_id
                JOIN claim_selected selected ON selected.id=COALESCE(l.canonical_id,l.id)
                LEFT JOIN claim_excluded excluded ON excluded.id=COALESCE(l.canonical_id,l.id)
                WHERE d.campaign_id=? AND d.scope=? AND d.status IN ('retry','unresolved') AND excluded.id IS NULL
                AND NOT EXISTS (SELECT 1 FROM claim_blocked_sources blocked WHERE blocked.source=json_extract(l.payload,'$.source_group_link'))
                AND NOT EXISTS (SELECT 1 FROM delivery_reference_waits wait WHERE wait.delivery_id=d.id AND wait.retry_at>?)
                AND NOT EXISTS (SELECT 1 FROM delivery_session_waits wait
                                WHERE wait.delivery_id=d.id AND wait.session_name=? AND wait.retry_at>?)
                AND (?=0 OR EXISTS (SELECT 1 FROM claim_ready ready WHERE ready.id=COALESCE(l.canonical_id,l.id)))
                AND (d.status='retry' OR EXISTS (
                    SELECT 1 FROM delivery_reference_failures attempted
                    WHERE attempted.delivery_id=d.id
                ))
                AND (SELECT count(*) FROM delivery_reference_failures f WHERE f.delivery_id=d.id) < ?
                AND NOT EXISTS (SELECT 1 FROM delivery_reference_failures f
                                WHERE f.delivery_id=d.id AND f.session_name=?)
                ORDER BY recently_deferred,d.id LIMIT 1""", (now, cid, scope, now, session_name, now,
                                           int(fresh_ready is not None), session_limit, session_name or '')).fetchone()
            lead = None
            if not retry or retry['recently_deferred']:
                lead = fresh_ready or conn.execute("""SELECT l.* FROM claim_selected selected JOIN leads l ON l.id=selected.id
                  LEFT JOIN claim_used used ON used.id=l.id LEFT JOIN claim_excluded excluded ON excluded.id=l.id
                  WHERE l.canonical_id IS NULL AND used.id IS NULL AND excluded.id IS NULL
                    AND NOT EXISTS (SELECT 1 FROM claim_blocked_sources blocked WHERE blocked.source=json_extract(l.payload,'$.source_group_link'))
                  ORDER BY l.id LIMIT 1""").fetchone()
            if retry and lead is None:
                conn.execute("UPDATE deliveries SET status='sending',error='',day=?,session_name=?,resolved_hash=NULL,group_id=?,slot=? WHERE id=?", (day, session_name, gid, group['slot'], retry['id']))
                payload = json.loads(retry['payload'])
                reference = conn.execute('SELECT session_name,access_hash FROM campaign_lead_references WHERE campaign_id=? AND lead_id=? AND (? IS NOT NULL AND session_name=?) ORDER BY updated DESC LIMIT 1',
                                         (cid, retry['lead_id'], session_name, session_name or '')).fetchone()
                if reference:
                    payload['access_hash'] = reference['access_hash']
                    payload['_reference_session'] = reference['session_name']
                return result({'id': retry['id'], 'lead_id': retry['lead_id'], 'payload': payload})
            if not lead:
                imported = conn.execute('SELECT count(*) FROM claim_selected').fetchone()[0]
                excluded = conn.execute(
                    'SELECT count(*) FROM claim_excluded excluded '
                    'JOIN claim_selected selected ON selected.id=excluded.id').fetchone()[0]
                # One contact can have old delivery rows under aliases that were
                # merged later. Classify the canonical identity once so this
                # diagnostic always agrees with the task's unique lead count.
                history = conn.execute("""
                    WITH ranked AS (
                        SELECT selected.id, MAX(CASE d.status
                                   WHEN 'added' THEN 7 WHEN 'unknown' THEN 6
                                   WHEN 'sending' THEN 5 WHEN 'unresolved' THEN 4
                                   WHEN 'retry' THEN 3 WHEN 'failed' THEN 2
                                   WHEN 'skipped' THEN 1 ELSE 0 END) AS state
                        FROM deliveries d
                        JOIN leads history_lead ON history_lead.id=d.lead_id
                        JOIN claim_selected selected
                          ON selected.id=COALESCE(history_lead.canonical_id,history_lead.id)
                        LEFT JOIN claim_excluded excluded ON excluded.id=selected.id
                        WHERE d.campaign_id=? AND d.scope=? AND excluded.id IS NULL
                        GROUP BY selected.id
                    ), identities AS (
                        SELECT selected.id,COALESCE(ranked.state,0) AS state
                        FROM claim_selected selected
                        LEFT JOIN claim_excluded excluded ON excluded.id=selected.id
                        LEFT JOIN ranked ON ranked.id=selected.id
                        WHERE excluded.id IS NULL
                    )
                    SELECT count(*) AS eligible,
                           sum(state=7) AS added, sum(state=6) AS unknown,
                           sum(state=5) AS sending, sum(state=4) AS unresolved,
                           sum(state=3) AS retry, sum(state=2) AS failed,
                           sum(state=1) AS skipped
                    FROM identities
                """, (cid, scope)).fetchone()
                labels = (
                    ('added', 'confirmados'), ('sending', 'em envio'),
                    ('unknown', 'aguardando confirmação'), ('retry', 'para nova tentativa'),
                    ('unresolved', 'com referência pendente'), ('failed', 'recusados'),
                    ('skipped', 'duplicados ignorados'))
                summary = ', '.join(
                    f'{history[key] or 0} {label}' for key, label in labels
                    if history[key]) or 'nenhum histórico registrado'
                noun = 'contato único' if imported == 1 else 'contatos únicos'
                removed = f'; {excluded} retirados da base ativa' if excluded else ''
                history_scope = 'deste grupo' if scope else 'desta tarefa'
                confirmation = '. Resultados sem confirmação não são reenviados automaticamente' if history['unknown'] else ''
                reason = 'nenhum contato foi importado para esta tarefa' if not imported else (
                    f'a fila compartilhada aguarda contatos aptos à próxima tentativa; base da tarefa: {imported} {noun}{removed}; '
                    f'histórico {history_scope}: {summary}{confirmation}')
                waiting = conn.execute('''SELECT count(*) AS total, min(wait.retry_at) AS next_retry
                                          FROM (
                                              SELECT delivery_id, max(retry_at) AS retry_at FROM (
                                                  SELECT delivery_id,retry_at FROM delivery_reference_waits
                                                  UNION ALL
                                                  SELECT delivery_id,retry_at FROM delivery_session_waits WHERE session_name=?
                                              ) GROUP BY delivery_id
                                          ) wait JOIN deliveries d ON d.id=wait.delivery_id
                                          JOIN leads l ON l.id=d.lead_id JOIN claim_selected selected ON selected.id=COALESCE(l.canonical_id,l.id)
                                          WHERE d.campaign_id=? AND d.scope=? AND d.status IN ('retry','unresolved') AND wait.retry_at>?''',
                                       (session_name, cid, scope, time.time())).fetchone()
                if waiting['total']:
                    until = datetime.fromtimestamp(waiting['next_retry'], BRASILIA_TIMEZONE).strftime('%d/%m/%Y %H:%M:%S')
                    reason += f'. {waiting["total"]} contato(s) aguardando atualização dos dados; próxima retomada a partir de {until} BRT'
                return result(None, reason)
            did = conn.execute("INSERT INTO deliveries(campaign_id,group_id,slot,lead_id,scope,day,status,session_name) VALUES(?,?,?,?,?,?,'sending',?)", (cid, gid, group['slot'], lead['id'], scope, day, session_name)).lastrowid
            payload = json.loads(lead['payload'])
            reference = conn.execute('SELECT session_name,access_hash FROM campaign_lead_references WHERE campaign_id=? AND lead_id=? AND (? IS NOT NULL AND session_name=?) ORDER BY updated DESC LIMIT 1',
                                     (cid, lead['id'], session_name, session_name or '')).fetchone()
            if reference:
                payload['access_hash'] = reference['access_hash']
                payload['_reference_session'] = reference['session_name']
            return result({'id': did, 'lead_id': lead['id'], 'payload': payload})

    def update_lead_access_hash(self, cid, session_name, telegram_id, access_hash):
        return self.update_lead_access_hashes(cid, session_name, [(telegram_id, access_hash)]) > 0

    def update_lead_access_hashes(self, cid, session_name, references):
        clean = [(int(uid), str(access_hash)) for uid, access_hash in references
                 if str(uid).isdigit() and re.fullmatch(r'-?[0-9]+', str(access_hash or '')) and -(2**63) <= int(access_hash) < 2**63 and int(access_hash) != 0]
        if not clean:
            return 0
        with self.db() as conn:
            ids = [uid for uid, _ in clean]
            aliases = {row['alias']: row['lead_id'] for row in conn.execute(
                'SELECT alias,lead_id FROM aliases WHERE alias IN (' + ','.join('?' * len(ids)) + ')',
                [f'id:{uid}' for uid in ids])}
            lead_ids = set()
            now = time.time()
            references_to_store = []
            for uid, access_hash in clean:
                lead_id = aliases.get(f'id:{uid}')
                if not lead_id:
                    continue
                canonical = conn.execute('SELECT COALESCE(canonical_id,id) FROM leads WHERE id=?', (lead_id,)).fetchone()
                if canonical:
                    lead_ids.add(canonical[0])
                    references_to_store.append((cid, canonical[0], session_name, access_hash, now))
            if not references_to_store:
                return 0
            changed_ids = set()
            for campaign_id, lead_id, account, access_hash, updated in references_to_store:
                previous = conn.execute('SELECT access_hash FROM campaign_lead_references WHERE campaign_id=? AND lead_id=? AND session_name=?',
                                        (campaign_id, lead_id, account)).fetchone()
                if previous is None or previous[0] != access_hash:
                    changed_ids.add(lead_id)
            conn.executemany('INSERT OR REPLACE INTO campaign_lead_references VALUES(?,?,?,?,?)', references_to_store)
            if not changed_ids:
                return len(references_to_store)
            lead_ids = changed_ids
            placeholders = ','.join('?' * len(lead_ids))
            params = (cid, *lead_ids)
            recoverable = [row[0] for row in conn.execute(f"""
                SELECT d.id FROM deliveries d
                WHERE d.campaign_id=? AND d.lead_id IN ({placeholders})
                  AND (d.status IN ('retry','unresolved') OR
                       (d.status='failed' AND (
                           EXISTS (SELECT 1 FROM delivery_reference_failures f WHERE f.delivery_id=d.id)
                           OR EXISTS (SELECT 1 FROM campaign_lead_exclusions e
                                      WHERE e.campaign_id=d.campaign_id AND e.lead_id=d.lead_id
                                        AND e.reason='LeadReferenceExhausted'))))
            """, params)]
            if recoverable:
                delivery_slots = ','.join('?' * len(recoverable))
                conn.execute(f"DELETE FROM delivery_reference_failures WHERE delivery_id IN ({delivery_slots}) AND session_name=?", (*recoverable, session_name))
                conn.execute(f"DELETE FROM delivery_reference_waits WHERE delivery_id IN ({delivery_slots})", recoverable)
                conn.execute(f"DELETE FROM delivery_session_waits WHERE delivery_id IN ({delivery_slots}) AND session_name=?",
                             (*recoverable, session_name))
                conn.execute(f"UPDATE deliveries SET status='retry',error='Hash atualizado pela sessão de origem.' WHERE id IN ({delivery_slots})", recoverable)
            conn.execute(f"DELETE FROM campaign_lead_exclusions WHERE campaign_id=? AND lead_id IN ({placeholders}) AND reason='LeadReferenceExhausted'", params)
        return len(references_to_store)

    def update_lead_profiles(self, cid, profiles):
        """Share public usernames by confirmed user ID, never another account's hash."""
        with self.db() as conn:
            for uid, username in profiles:
                alias = conn.execute('SELECT lead_id FROM aliases WHERE alias=?', (f'id:{uid}',)).fetchone()
                if not alias:
                    continue
                row = conn.execute('SELECT id,payload FROM leads WHERE id=(SELECT COALESCE(canonical_id,id) FROM leads WHERE id=?)', (alias[0],)).fetchone()
                if not row:
                    continue
                selected = conn.execute('SELECT 1 FROM campaign_leads selected JOIN leads l ON l.id=selected.lead_id WHERE selected.campaign_id=? AND COALESCE(l.canonical_id,l.id)=? LIMIT 1', (cid, row[0])).fetchone()
                if not selected:
                    continue
                payload = json.loads(row[1])
                payload['username'] = username or ''
                conn.execute('UPDATE leads SET payload=? WHERE id=?', (json.dumps(payload), row[0]))

    def register_source_collector(self, cid, source_link, session_name):
        with self.db() as conn:
            conn.execute('INSERT OR IGNORE INTO campaign_source_collectors VALUES(?,?,?,?)',
                         (cid, source_link, session_name, time.time()))
            row = conn.execute('SELECT session_name FROM campaign_source_collectors WHERE campaign_id=? AND source_link=?',
                               (cid, source_link)).fetchone()
            return row['session_name'] if row else None

    def source_scan_progress(self, cid, source_link, session_name):
        with self.db() as conn:
            row = conn.execute('SELECT offset,refreshed,retry_at,complete FROM campaign_source_scan_progress WHERE campaign_id=? AND source_link=? AND session_name=?',
                               (cid, source_link, session_name)).fetchone()
            return dict(row) if row else {}

    def save_source_scan_progress(self, cid, source_link, session_name, state):
        with self.db() as conn:
            conn.execute('INSERT OR REPLACE INTO campaign_source_scan_progress VALUES(?,?,?,?,?,?,?)',
                         (cid, source_link, session_name, state.get('offset', 0), state.get('refreshed', 0),
                          state.get('retry_at', 0), int(state.get('complete', False))))

    def get_source_collector(self, cid, source_link):
        with self.db() as conn:
            row = conn.execute('SELECT session_name FROM campaign_source_collectors WHERE campaign_id=? AND source_link=?',
                               (cid, source_link)).fetchone()
            return row['session_name'] if row else None

    def clear_source_collector(self, cid, source_link, session_name):
        with self.db() as conn:
            conn.execute('DELETE FROM campaign_source_collectors WHERE campaign_id=? AND source_link=? AND session_name=?',
                         (cid, source_link, session_name))
            conn.execute('DELETE FROM campaign_source_scan_progress WHERE campaign_id=? AND source_link=? AND session_name=?',
                         (cid, source_link, session_name))
            conn.execute('''DELETE FROM campaign_lead_references
                            WHERE campaign_id=? AND session_name=? AND lead_id IN (
                                SELECT DISTINCT COALESCE(selected.canonical_id,selected.id)
                                FROM campaign_leads link JOIN leads selected ON selected.id=link.lead_id
                                WHERE link.campaign_id=? AND json_extract(selected.payload,'$.source_group_link')=?)''',
                         (cid, session_name, cid, source_link))

    def release_source_collector(self, cid, source_link, session_name):
        """Release an exhausted scan while retaining hashes already collected."""
        with self.db() as conn:
            conn.execute('DELETE FROM campaign_source_collectors WHERE campaign_id=? AND source_link=? AND session_name=?',
                         (cid, source_link, session_name))

    def replace_source_collector(self, cid, source_link, previous_name, next_name):
        """Transfer the collector without touching either account's saved references."""
        with self.db() as conn:
            return bool(conn.execute(
                """UPDATE campaign_source_collectors SET session_name=?, updated=?
                   WHERE campaign_id=? AND source_link=? AND session_name=?""",
                (next_name, time.time(), cid, source_link, previous_name),
            ).rowcount)

    def lookup_lead_access_hash(self, cid, session_name, telegram_id):
        with self.db() as conn:
            alias = conn.execute('SELECT lead_id FROM aliases WHERE alias=?', (f'id:{int(telegram_id)}',)).fetchone()
            if not alias:
                return None
            lead = conn.execute('SELECT COALESCE(canonical_id,id) FROM leads WHERE id=?', (alias['lead_id'],)).fetchone()
            if not lead:
                return None
            row = conn.execute('SELECT access_hash FROM campaign_lead_references WHERE campaign_id=? AND lead_id=? AND session_name=?',
                               (cid, lead[0], session_name)).fetchone()
            return row['access_hash'] if row else None

    def defer_reference(self, did, message, seconds=30, session_name=None):
        with self.db() as conn:
            conn.execute("UPDATE deliveries SET status='retry',error=? WHERE id=?", (str(message)[:1000], did))
            retry_at = time.time() + max(0, seconds)
            if session_name is None:
                conn.execute('INSERT OR REPLACE INTO delivery_reference_waits VALUES(?,?)', (did, retry_at))
            else:
                conn.execute('INSERT OR REPLACE INTO delivery_session_waits VALUES(?,?,?)',
                             (did, session_name, retry_at))

    def reference_attempts(self, did):
        with self.db() as conn:
            return {row['session_name'] for row in conn.execute('SELECT session_name FROM delivery_reference_failures WHERE delivery_id=?', (did,))}

    def reference_failed(self, did, name, names, error):
        with self.db() as conn:
            conn.execute('INSERT OR REPLACE INTO delivery_reference_failures VALUES(?,?,?)', (did, name, str(error)[:1000]))
            attempted = {row['session_name'] for row in conn.execute('SELECT session_name FROM delivery_reference_failures WHERE delivery_id=?', (did,))}
            session_limit = max(1, len(set(names)))
            exhausted = set(names) <= attempted or len(attempted) >= session_limit
            delivery = conn.execute('SELECT campaign_id,lead_id FROM deliveries WHERE id=?', (did,)).fetchone()
            detail = ' '.join(str(error).split())[:180]
            if exhausted:
                reason = 'LeadReferenceExhausted'
                conn.execute("UPDATE deliveries SET status='failed',error=? WHERE id=?",
                             (f'Referência inválida após {len(attempted)} sessões: {detail}'[:1000], did))
                inserted = conn.execute('INSERT OR IGNORE INTO campaign_lead_exclusions VALUES(?,?,?,?)',
                                        (delivery['campaign_id'], delivery['lead_id'], reason, time.time())).rowcount
                message = (f'referência recusada pelas {session_limit} sessões selecionadas; contato retirado da base ativa desta tarefa e mantido no histórico. Último motivo: {detail}')
                if inserted:
                    conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)',
                                 (delivery['campaign_id'], f"Lead #{delivery['lead_id']} removido da base ativa e da exportação da tarefa após falha de referência em todas as sessões. O grupo de origem não forneceu hash válido.", time.time()))
            else:
                conn.execute("UPDATE deliveries SET status='retry',error=? WHERE id=?", (str(error)[:1000], did))
                message = (f'referência indisponível nesta sessão ({detail}); {len(attempted)}/{session_limit} sessões tentadas. Outra sessão poderá tentar; contato preservado')
            conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)',
                         (delivery['campaign_id'], f"Lead #{delivery['lead_id']} · sessão {name}: {message}.", time.time()))
        return exhausted

    def retry_expired_invite_deliveries(self, gid):
        with self.db() as conn:
            rows = conn.execute("SELECT id,error FROM deliveries WHERE group_id=? AND status='unknown'", (gid,)).fetchall()
            for delivery in rows:
                if expired_group_invite(delivery['error']):
                    conn.execute("UPDATE deliveries SET status='retry' WHERE id=?", (delivery['id'],))

    def finish(self, did, status, error='', error_kind=''):
        with self.db() as conn:
            conn.execute("UPDATE deliveries SET status=?,error=?,confirmed_at=CASE WHEN ?='added' THEN COALESCE(confirmed_at,?) ELSE confirmed_at END WHERE id=?", (status, error[:1000], status, time.time(), did))
            if status == 'failed' and error_kind == 'InputUserDeactivatedError':
                delivery = conn.execute('SELECT campaign_id,lead_id FROM deliveries WHERE id=?', (did,)).fetchone()
                inserted = conn.execute('INSERT OR IGNORE INTO campaign_lead_exclusions VALUES(?,?,?,?)',
                                        (delivery['campaign_id'], delivery['lead_id'], error_kind, time.time())).rowcount
                if inserted:
                    conn.execute('INSERT INTO events(campaign_id,message,created) VALUES(?,?,?)',
                                 (delivery['campaign_id'], f"Lead #{delivery['lead_id']} retirado da base ativa e da exportação desta tarefa ({error_kind}). Referência inválida ou conta desativada; histórico preservado.", time.time()))

    def reserve_identity(self, did, telegram_id):
        """Final dedup check after resolving a phone/username to its Telegram ID."""
        with self.db() as conn:
            try:
                conn.execute('UPDATE deliveries SET resolved_id=? WHERE id=?', (str(telegram_id), did))
            except sqlite3.IntegrityError:
                return False
        return True

    def recover(self):
        with self.db() as conn:
            # Older reconciliation discarded contacts proven absent from the group.
            conn.execute("UPDATE deliveries SET status='retry' WHERE status='failed' AND error='Reconciliação: lead não participa do grupo; vaga liberada sem reenviar o convite.'")
            # Restore references previously discarded on a single account's failure.
            affected = conn.execute("SELECT campaign_id,lead_id FROM campaign_lead_exclusions WHERE reason IN ('LeadReferenceInvalidError','UserIdInvalidError')").fetchall()
            for row in affected:
                conn.execute("UPDATE deliveries SET status='retry' WHERE campaign_id=? AND lead_id=? AND status='failed'", (row['campaign_id'], row['lead_id']))
            conn.execute("DELETE FROM campaign_lead_exclusions WHERE reason IN ('LeadReferenceInvalidError','UserIdInvalidError')")
            conn.execute("""UPDATE deliveries SET status='retry',error='Retomada: outras sessões selecionadas ainda podem resolver esta referência.'
                            WHERE status='unresolved' AND id IN (
                                SELECT delivery.id FROM deliveries delivery
                                JOIN campaigns campaign ON campaign.id=delivery.campaign_id
                                WHERE (SELECT count(*) FROM delivery_reference_failures failure
                                       WHERE failure.delivery_id=delivery.id) > 0
                                  AND (SELECT count(*) FROM delivery_reference_failures failure
                                       WHERE failure.delivery_id=delivery.id) <
                                      max(1, json_array_length(json_extract(campaign.settings, '$.sessions')))
                            )""")
            conn.execute("""UPDATE deliveries SET status='failed',error='Referência inválida após todas as sessões: contato removido da base ativa desta tarefa.'
                            WHERE status='retry' AND id IN (
                                SELECT failure.delivery_id FROM delivery_reference_failures failure
                                JOIN deliveries delivery ON delivery.id=failure.delivery_id
                                JOIN campaigns campaign ON campaign.id=delivery.campaign_id
                                GROUP BY failure.delivery_id
                                HAVING count(*) >= max(1, json_array_length(json_extract(campaign.settings, '$.sessions')))
                            )""")
            conn.execute("""UPDATE deliveries SET status='failed',error='Referência inválida após todas as sessões: contato removido da base ativa desta tarefa.'
                            WHERE status='unresolved' AND id IN (
                                SELECT failure.delivery_id FROM delivery_reference_failures failure
                                JOIN deliveries delivery ON delivery.id=failure.delivery_id
                                JOIN campaigns campaign ON campaign.id=delivery.campaign_id
                                GROUP BY failure.delivery_id
                                HAVING count(*) >= max(1, json_array_length(json_extract(campaign.settings, '$.sessions')))
                            )""")
            conn.execute("""INSERT OR IGNORE INTO campaign_lead_exclusions(campaign_id,lead_id,reason,created)
                            SELECT DISTINCT campaign_id,lead_id,'LeadReferenceExhausted',?
                            FROM deliveries WHERE status='failed'
                              AND error LIKE 'Referência inválida após % sessões:%'""", (time.time(),))
            # Older releases paused running tasks on restart. This exact note
            # distinguishes those automatic pauses from an explicit user pause.
            conn.execute("UPDATE campaigns SET status='running',error='' WHERE status='paused' AND error='Servidor reiniciado. Clique em Iniciar para continuar.'")
            conn.execute("UPDATE deliveries SET status='unknown',error='Resultado não confirmado antes da interrupção' WHERE status='sending'")
            conn.execute("UPDATE groups SET status='error',error='Criação interrompida. Verifique o Telegram e substitua por link para evitar recriar.' WHERE status='creating'")
            conn.execute("UPDATE ownership_transfers SET status='unknown' WHERE status='pending'")
            conn.execute("UPDATE group_deletions SET status='unknown' WHERE status='pending'")
            conn.execute("UPDATE groups SET status='error',error='Exclusão interrompida sem confirmação. Confira o grupo no Telegram.' WHERE id IN (SELECT group_id FROM group_deletions WHERE status='unknown') AND current=1")

    def present_events(self, conn, events, cid=None):
        """Attach display names to old and new logs without changing their evidence."""
        events = [dict(event) for event in events]
        ids = {int(match[1]) for event in events
               if (match := re.search(r'\blead #(\d+)', event['message'], re.I))}
        leads = {}
        if ids:
            slots = ','.join('?' * len(ids))
            leads = {row['id']: json.loads(row['payload']) for row in conn.execute(
                f'SELECT id,payload FROM leads WHERE id IN ({slots})', tuple(ids))}
        campaigns = {event.get('campaign_id', cid) for event in events}
        groups = {}
        for campaign in campaigns:
            groups.update({(campaign, row['slot']): row['title'] for row in conn.execute(
                'SELECT slot,title FROM groups WHERE campaign_id=? ORDER BY current ASC,id ASC', (campaign,))})
        for event in events:
            raw = event['message']
            lead = re.search(r'\blead #(\d+)', raw, re.I)
            group = re.search(r'Grupo (\d+)', raw)
            account = re.search(r'sessão ([^ :·;]+)', raw, re.I)
            payload = leads.get(int(lead[1]), {}) if lead else {}
            display_name = ' '.join(str(payload.get(key) or '').strip() for key in ('first_name', 'last_name')).strip()
            username = str(payload.get('username') or '').lstrip('@')
            context = {}
            if lead:
                context.update(contact_name=display_name or ('@' + username if username else f'Contato #{payload.get("id") or lead[1]}'),
                               username=username, lead_id=int(lead[1]))
            if group:
                context['group_name'] = groups.get((event.get('campaign_id', cid), int(group[1])), f'Grupo {group[1]}')
            if account:
                context['session'] = account[1]
            event['context'] = context
        return events

    def task_list(self):
        """Read the rows shown in the overview without loading activity or lead details."""
        with self.db() as conn:
            conn.execute('BEGIN')
            tasks = {}
            for row in conn.execute('SELECT id,name,status,error,settings FROM campaigns ORDER BY id DESC'):
                task = dict(row)
                settings = json.loads(task['settings'])
                task['settings'] = {key: settings[key] for key in ('limit_scope', 'daily_limit')}
                task.update(summary_only=True, groups=[], counts={})
                tasks[task['id']] = task

            for row in conn.execute("""SELECT g.campaign_id,g.slot,g.daily_limit,
                                             json_extract(c.settings,'$.limit_scope') AS limit_scope
                                      FROM groups g JOIN campaigns c ON c.id=g.campaign_id
                                      WHERE g.current=1 ORDER BY g.slot"""):
                task = tasks[row['campaign_id']]
                cycle, _ = self.quota_cycle(conn, task['id'], row['slot'] if row['limit_scope'] == 'group' else 0)
                added = conn.execute("""SELECT count(*) FROM deliveries
                                        WHERE campaign_id=? AND slot=? AND day=? AND status='added'""",
                                     (task['id'], row['slot'], cycle)).fetchone()[0]
                task['groups'].append({'daily_limit': row['daily_limit'], 'today_added': added})

            for row in conn.execute(f"""SELECT d.campaign_id,d.status,count(*) AS total
                                        FROM deliveries d JOIN leads l ON l.id=d.lead_id
                                        WHERE d.status IN ('added','unknown','sending')
                                          AND {DELIVERY_CONTACT_SELECTED}
                                        GROUP BY d.campaign_id,d.status"""):
                tasks[row['campaign_id']]['counts'][row['status']] = row['total']
            return {'campaigns': list(tasks.values())}

    def snapshot(self, task_id=None):
        with self.db() as conn:
            result = {'campaigns': []}
            if task_id is None:
                ids = [row[0] for row in conn.execute('SELECT id FROM campaigns ORDER BY id DESC')]
                result['total_leads'] = conn.execute('SELECT count(*) FROM leads WHERE canonical_id IS NULL').fetchone()[0]
                result['assigned_leads'] = conn.execute('SELECT count(*) FROM (SELECT cl.campaign_id,COALESCE(l.canonical_id,l.id) FROM campaign_leads cl JOIN leads l ON l.id=cl.lead_id GROUP BY cl.campaign_id,COALESCE(l.canonical_id,l.id))').fetchone()[0]
            else:
                ids = [row[0] for row in conn.execute('SELECT id FROM campaigns WHERE id=?', (task_id,))]
            for cid in ids:
                task = self.get(cid)
                source = conn.execute('SELECT filename,imported FROM campaign_sources WHERE campaign_id=?', (cid,)).fetchone()
                task['lead_source'] = dict(source) if source else None
                task['lead_count'] = self._lead_count(conn, cid)
                task['excluded_lead_count'] = conn.execute('SELECT count(DISTINCT COALESCE(l.canonical_id,l.id)) FROM campaign_lead_exclusions e JOIN leads l ON l.id=e.lead_id WHERE e.campaign_id=?', (cid,)).fetchone()[0]
                task['active_lead_count'] = max(0, task['lead_count'] - task['excluded_lead_count'])
                task['groups'] = self.groups(cid)
                task['session_waits'] = session_wait_details(os.path.dirname(self.path), task['settings'].get('sessions', []))
                cleared = conn.execute('SELECT through_id FROM log_clears WHERE campaign_id=?', (cid,)).fetchone()
                task['logs_cleared_through'] = cleared['through_id'] if cleared else 0
                task['events'] = self.present_events(conn, conn.execute('SELECT id,message,created FROM events WHERE campaign_id=? AND id>? ORDER BY id DESC LIMIT 500', (cid, task['logs_cleared_through'])), cid)
                task['counts'] = self._delivery_counts(conn, cid)
                task['lead_progress'] = self._lead_progress(conn, cid)
                task['execution_state'] = task['status']
                task['execution_reason'] = ''
                snapshot_reconciling = task_id is None and task['status'] == 'running' and task['counts'].get('unknown') and not task['counts'].get('sending')
                if snapshot_reconciling and self.current_base_exhausted(cid, task['settings'].get('sessions', []), ignore_unknown=True):
                    task['execution_state'] = 'reconciling'
                    task['execution_reason'] = f"Sem contatos novos disponíveis nesta lista. Verificando {task['counts']['unknown']} resultados anteriores sem confirmação. Nenhum contato incerto será reenviado sem verificar a participação no Telegram. Importe novos contatos para novas adições."
                task['active_sessions'] = [row['session_name'] for row in conn.execute("SELECT DISTINCT session_name FROM deliveries WHERE campaign_id=? AND status='sending' AND session_name IS NOT NULL", (cid,))]
                for group in task['groups']:
                    group['added'] = conn.execute("SELECT count(*) FROM deliveries WHERE group_id=? AND status='added'", (group['id'],)).fetchone()[0]
                per_group = task['settings']['limit_scope'] == 'group'
                scopes = [(g['slot'], g['daily_limit']) for g in task['groups']] if per_group else [(0, task['settings']['daily_limit'])]
                starts, reached = [], []
                for scope, goal in scopes:
                    cycle, expires = self.quota_cycle(conn, cid, scope)
                    if expires:
                        starts.append(expires - 86400)
                    params = (cid, cycle, scope, goal) if scope else (cid, cycle, goal)
                    rows = conn.execute("SELECT confirmed_at FROM deliveries WHERE campaign_id=? AND day=? AND status='added'" + (' AND slot=?' if scope else '') + ' ORDER BY confirmed_at LIMIT ?', params).fetchall()
                    # Old confirmations have no timestamp: never invent a completion time.
                    reached.append(rows[goal - 1][0] if len(rows) >= goal and all(r[0] for r in rows[:goal]) else None)
                task['timing'] = {'created_at': task['created'], 'started_at': task.get('started_at') if task['status'] == 'running' else None, 'cycle_started_at': min(starts) if starts else None,
                                  'goal_reached_at': max(reached) if reached and all(reached) else None}
                result['campaigns'].append(task)
            return result

    def dashboard_summary(self):
        with self.db() as conn:
            assigned = conn.execute(
                """SELECT count(*) FROM (
                    SELECT cl.campaign_id, COALESCE(l.canonical_id, l.id)
                    FROM campaign_leads cl JOIN leads l ON l.id=cl.lead_id
                    GROUP BY cl.campaign_id, COALESCE(l.canonical_id, l.id)
                )"""
            ).fetchone()[0]
            tasks = [dict(row) for row in conn.execute('SELECT id, name, status FROM campaigns ORDER BY id DESC')]
            added = dict(conn.execute(
                f"""SELECT d.campaign_id, count(*)
                FROM deliveries d JOIN leads l ON l.id=d.lead_id
                WHERE d.status='added' AND {DELIVERY_CONTACT_SELECTED}
                GROUP BY d.campaign_id"""
            ))
            groups = {}
            for row in conn.execute("""SELECT g.campaign_id, g.status FROM groups g
                                       JOIN campaigns c ON c.id=g.campaign_id WHERE c.status='running' AND g.current=1"""):
                groups.setdefault(row['campaign_id'], []).append({'status': row['status']})
            for task in tasks:
                task['counts'] = {'added': added.get(task['id'], 0)}
                task['groups'] = groups.get(task['id'], [])
            return {'assigned_leads': assigned, 'campaigns': tasks}


async def grant_full_group_admin(client, peer, user, rank=''):
    from telethon.tl.functions.channels import EditAdminRequest
    from telethon.tl.types import ChatAdminRights

    rights = ChatAdminRights()
    for field in (*GROUP_ADMIN_RIGHTS, 'post_messages', 'edit_messages'):
        if hasattr(rights, field):
            setattr(rights, field, True)
    await client(EditAdminRequest(channel=peer, user_id=user, admin_rights=rights, rank=rank))


GROUP_ADMIN_RIGHTS = (
    'change_info', 'delete_messages', 'ban_users', 'invite_users',
    'pin_messages', 'add_admins', 'anonymous', 'manage_call', 'other',
    'manage_topics', 'post_stories', 'edit_stories', 'delete_stories',
    'manage_direct_messages', 'manage_ranks', 'manage_linked_peers',
    'manage_welcome_messages',
)


def has_full_group_admin_rights(participant):
    from telethon.tl.types import ChatAdminRights
    rights = getattr(participant, 'admin_rights', None)
    supported = ChatAdminRights()
    return rights is not None and all(getattr(rights, field, False) for field in GROUP_ADMIN_RIGHTS if hasattr(supported, field))


def creator_session_available(info):
    status = str((info or {}).get('status') or 'active').lower()
    return bool(info and info.get('active', True)
                and status not in {'invalid', 'corrupted', 'disconnected', 'banned'})


def admin_repair_error(error):
    detail = str(error)
    if 'spamreported' in detail.replace(' ', '').lower() or type(error).__name__ == 'UserRestrictedError':
        return 'A conta criadora está limitada por spam no Telegram. Verifique a conta no @SpamBot e tente novamente.'
    return detail or type(error).__name__


async def repair_group_admins(client, peer):
    from telethon.tl.functions.channels import GetParticipantRequest
    from telethon.tl.types import ChannelParticipantCreator, ChannelParticipantAdmin, ChannelParticipantsAdmins

    current = await client(GetParticipantRequest(peer, 'me'))
    if not isinstance(current.participant, ChannelParticipantCreator):
        raise ValueError('A sessão criadora não é mais dona deste grupo no Telegram.')

    updated = 0
    unchanged = 0
    errors = []
    async for user in client.iter_participants(peer, filter=ChannelParticipantsAdmins()):
        participant = user.participant
        if not isinstance(participant, ChannelParticipantAdmin):
            continue
        if has_full_group_admin_rights(participant):
            unchanged += 1
            continue
        try:
            await grant_full_group_admin(client, peer, user, participant.rank or '')
            updated += 1
        except Exception as error:
            account = f'@{user.username}' if user.username else str(user.id)
            message = admin_repair_error(error)
            errors.append(f'{account}: {message}')
            if 'limitada por spam' in message:
                break
    return {'updated': updated, 'unchanged': unchanged, 'errors': errors}


class TelegramCampaignGateway:
    def __init__(self, paths, sessions, api):
        self.paths, self.sessions, self.api = paths, sessions, api
        self.clients = {}
        self.peers = {}
        self.client_locks = {}
        self.operation_locks = {}
        self.invite_links = {}
        self.invite_locks = {}
        self.source_locks = {}
        self.source_scan_state = {}
        self.source_group_ids = {}
        self.username_retry_at = {}
        self.confirmation_details = {}
        self.confirmation_member_pages = {}
        self.confirmation_account_retry = {}
        self.source_reference_retry_at = {}
        self.source_reference_errors = {}

    async def client(self, name):
        async with self.client_locks.setdefault(name, asyncio.Lock()):
            return await self._connect_client(name)

    async def _connect_client(self, name):
        client = self.clients.get(name)
        try:
            if client is None:
                from telethon import TelegramClient
                info = self.sessions[name]
                client = TelegramClient(os.path.join(self.paths['sessions_dir'], name),
                                        info.get('api_id') or self.api[0], info.get('api_hash') or self.api[1],
                                        flood_sleep_threshold=0, request_retries=0, raise_last_call_error=True)
                needs_connection = True
            else:
                needs_connection = not client.is_connected()
            if needs_connection:
                await client.connect()
                if not await client.is_user_authorized():
                    raise ValueError(f'Sessão {name} não autorizada')
            # Publish only after connection and authorization have completed.
            self.clients[name] = client
            return client
        except BaseException as error:
            if session_auth_error(error) is not None:
                session_auth_error(error).session_name = name
            if self.clients.get(name) is client:
                self.clients.pop(name, None)
            if client is not None:
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=5)
                except (Exception, asyncio.CancelledError):
                    logging.getLogger(__name__).warning('Limpeza da conexão interrompida para a sessão %s; cliente removido do pool.', name)
            if sqlite_lock_error(error):
                raise CampaignSessionDatabaseBusy(f'Banco da sessão {name} temporariamente ocupado') from error
            raise

    async def resolve(self, client, reference):
        from telethon.tl.functions.messages import ImportChatInviteRequest, CheckChatInviteRequest
        from telethon.tl.functions.channels import JoinChannelRequest
        from telethon.tl.types import ChatInviteAlready
        match = re.search(r't\.me/(?:\+|joinchat/)([\w-]+)', reference)
        if match:
            invite = await client(CheckChatInviteRequest(match[1]))
            if isinstance(invite, ChatInviteAlready):
                return invite.chat
            result = await client(ImportChatInviteRequest(match[1]))
            updates = getattr(result, 'updates', result)
            chats = getattr(result, 'chats', None) or getattr(updates, 'chats', None)
            if chats:
                return chats[0]
            # A short update may omit entities. Confirm membership through the
            # original invite instead of repeating the join request.
            confirmed = await client(CheckChatInviteRequest(match[1]))
            if isinstance(confirmed, ChatInviteAlready):
                return confirmed.chat
            raise ValueError('Entrada no grupo ainda não confirmada. Verifique se o convite exige aprovação ou verificação no Telegram.')
        entity = await client.get_entity(reference)
        await client(JoinChannelRequest(entity))
        return entity

    async def source_group_by_id(self, client, group_id):
        """Recover a renamed source using only this account's cache/dialogs."""
        from telethon.tl.types import PeerChannel
        from telethon.utils import resolve_id
        group_id = int(group_id)
        if group_id < 0:
            group_id = resolve_id(group_id)[0]
        try:
            chat = await client.get_entity(PeerChannel(group_id))
            if getattr(chat, 'id', None) == group_id:
                return chat
        except Exception as error:
            if session_auth_error(error) or session_restriction(error) or frozen_account(error) or transient_request(error):
                raise
            if not isinstance(error, (ValueError, KeyError, TypeError)) and type(error).__name__ not in {'ChannelPrivateError', 'ChannelInvalidError', 'ChatIdInvalidError'}:
                raise
        async for dialog in client.iter_dialogs():
            chat = dialog.entity
            if getattr(chat, 'id', None) == group_id and (getattr(dialog, 'is_group', False) or getattr(dialog, 'is_channel', False)):
                return chat
        return None

    async def resolve_source_group(self, client, reference, source_id=None):
        """Resolve the current link, recovering renamed groups by their exact ID."""
        from telethon.tl.functions.contacts import ResolveUsernameRequest
        from telethon.tl.functions.channels import JoinChannelRequest
        from telethon.errors import UserAlreadyParticipantError, UsernameNotOccupiedError, UsernameInvalidError
        from telethon.utils import resolve_id
        reference = str(reference).strip()
        expected = abs(int(source_id)) if source_id is not None and str(source_id).lstrip('-').isdigit() else None
        if source_id is not None and str(source_id).startswith('-') and expected:
            expected = resolve_id(int(source_id))[0]
        match = re.fullmatch(r'(?:(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/|@)([A-Za-z][A-Za-z0-9_]{3,31})/?(?:\?.*)?', reference)
        try:
            if not match:
                chat = await self.resolve(client, reference)
                if expected and getattr(chat, 'id', None) != expected:
                    raise SourceReferenceInvalidError('O link de origem aponta para outro grupo. Informe o link atual do grupo originalmente extraído.')
                return chat
            resolved = await client(ResolveUsernameRequest(match.group(1)))
            chats = list(getattr(resolved, 'chats', ()) or ())
            if not chats:
                raise SourceReferenceInvalidError(f'A origem {reference} não corresponde a um grupo. Informe o link atual do grupo de origem.')
            chat = chats[0]
            if expected and getattr(chat, 'id', None) != expected:
                raise SourceReferenceInvalidError(f'O endereço {reference} agora aponta para outro grupo. Informe o link atual da origem de ID {expected}.')
        except (UsernameNotOccupiedError, UsernameInvalidError) as error:
            chat = await self.source_group_by_id(client, expected) if expected else None
            if chat is None:
                raise SourceReferenceInvalidError(
                    f'O endereço de origem {reference} não foi encontrado pelo Telegram. '
                    + (f'O grupo de ID {expected} também não está acessível nesta sessão. ' if expected else 'A lista importada não informa o ID do grupo para recuperá-lo automaticamente. ')
                    + 'Informe o link atual do grupo de origem; repetir a coleta com o mesmo endereço não resolve.'
                ) from error
            getattr(self, 'audit', lambda message: None)(
                f'Endereço de origem desatualizado: grupo de ID {expected} recuperado pela própria sessão.')
        try:
            await client(JoinChannelRequest(chat))
        except UserAlreadyParticipantError:
            pass
        return chat

    async def create(self, group, name, persist):
        from telethon.tl.functions.channels import CreateChannelRequest
        from telethon.tl.functions.messages import ExportChatInviteRequest, EditChatDefaultBannedRightsRequest
        from telethon.tl.types import ChatBannedRights
        client = await self.client(name)
        if group['reference']:
            entity = await self.resolve(client, group['reference'])
            if not getattr(entity, 'megagroup', False):
                raise ValueError('O link deve apontar para um supergrupo')
        else:
            result = await client(CreateChannelRequest(title=group['title'], about=group.get('description') or group['title'], megagroup=True))
            entity = result.chats[0]
        # Persist the identity before subsequent Telegram requests can fail.
        persist(channel_id=str(entity.id), access_hash=str(entity.access_hash), creator=name)
        self.peers[(group['id'], name)] = entity
        if not group['reference']:
            await client(EditChatDefaultBannedRightsRequest(peer=entity, banned_rights=ChatBannedRights(until_date=None, invite_users=False, change_info=True, pin_messages=True)))
            image_name = group.get('group_image')
            if image_name:
                from telethon.tl.functions.channels import EditPhotoRequest
                from telethon.tl.types import InputChatUploadedPhoto
                image_path = os.path.join(self.paths['data_dir'], 'campaign_media', image_name)
                photo = await client.upload_file(image_path)
                await client(EditPhotoRequest(channel=entity, photo=InputChatUploadedPhoto(file=photo)))
        invite = await client(ExportChatInviteRequest(peer=entity))
        return {'channel_id': str(entity.id), 'access_hash': str(entity.access_hash), 'creator': name, 'invite': invite.link}

    async def renew_invite(self, group, stale=None):
        from telethon.tl.functions.messages import ExportChatInviteRequest
        gid = group['id']
        async with self.invite_locks.setdefault(gid, asyncio.Lock()):
            current = self.invite_links.get(gid)
            if current and current != stale:
                return current
            try:
                owner, owner_peer = await self.peer(group, group['creator'])
                result = await owner(ExportChatInviteRequest(peer=owner_peer))
            except Exception as error:
                if transient_request(error) or session_auth_error(error) or session_restriction(error) or frozen_account(error):
                    raise
                raise GroupAccessError(f'Não foi possível renovar o convite pela sessão criadora ({type(error).__name__}). Confira o acesso e a permissão de gerar convites nesta conta.') from error
            if not getattr(result, 'link', None):
                raise ValueError('O Telegram não retornou um novo convite para este grupo.')
            self.invite_links[gid] = result.link
            persist = getattr(self, 'persist_group', None)
            if persist:
                persist(gid, invite=result.link)
            getattr(self, 'audit', lambda message: None)(
                f"Grupo {group['slot']}: convite expirado ou indisponível renovado pela sessão criadora. O mesmo grupo foi preservado.")
            return result.link

    async def cached_group_membership(self, client, group):
        """Use this account's existing membership even when an invite link expired."""
        from telethon import utils
        from telethon.tl.types import PeerChannel, ChannelParticipant, ChannelParticipantSelf, ChannelParticipantAdmin, ChannelParticipantCreator
        from telethon.tl.functions.channels import GetParticipantRequest
        try:
            cached = await client.get_input_entity(PeerChannel(int(group['channel_id'])))
            peer = utils.get_input_channel(cached)
            if int(peer.channel_id) != int(group['channel_id']):
                return None
            result = await client(GetParticipantRequest(peer, 'me'))
            if isinstance(result.participant, (ChannelParticipant, ChannelParticipantSelf, ChannelParticipantAdmin, ChannelParticipantCreator)):
                return peer
        except Exception as error:
            if transient_request(error) or session_auth_error(error) or session_restriction(error) or frozen_account(error):
                raise
            if not isinstance(error, (ValueError, TypeError, KeyError)) and type(error).__name__ not in {
                'UserNotParticipantError', 'ChannelPrivateError', 'ChannelInvalidError', 'ChatAdminRequiredError', 'ParticipantIdInvalidError'}:
                raise
        return None

    async def peer(self, group, name):
        from telethon.tl.types import InputChannel
        key = (group['id'], name)
        client = await self.client(name)
        if key not in self.peers:
            if name == group['creator']:
                self.peers[key] = InputChannel(int(group['channel_id']), int(group['access_hash']))
            else:
                existing = await self.cached_group_membership(client, group)
                if existing is not None:
                    self.peers[key] = existing
                    return client, existing
                reference = self.invite_links.get(group['id']) or group['invite'] or group['reference']
                try:
                    if not reference:
                        reference = await self.renew_invite(group)
                    try:
                        entity = await self.resolve(client, reference)
                    except Exception as error:
                        if not expired_group_invite(error):
                            raise
                        reference = await self.renew_invite(group, stale=reference)
                        entity = await self.resolve(client, reference)
                    if int(entity.id) != int(group['channel_id']):
                        raise ValueError('O convite aponta para outro grupo. Entrada interrompida para preservar o destino da tarefa.')
                    self.peers[key] = entity
                except Exception as error:
                    if expired_group_invite(error):
                        raise GroupAccessError('O convite do grupo expirou e não foi possível renová-lo. Verifique o acesso e a permissão da sessão criadora.') from error
                    raise
        return client, self.peers[key]

    async def warm(self, group, name, phrase, image=None):
        client, peer = await self.peer(group, name)
        if image:
            await client.send_file(peer, image)
        else:
            await client.send_message(peer, phrase)

    async def member_count(self, group):
        from telethon.tl.functions.channels import GetFullChannelRequest
        client, peer = await self.peer(group, group['creator'])
        result = await client(GetFullChannelRequest(peer))
        count = getattr(result.full_chat, 'participants_count', None)
        if not isinstance(count, int) or count < 0:
            raise ValueError('O Telegram não informou a quantidade de membros.')
        return count

    async def remove_deleted_members(self, group):
        """Remove usuários com conta excluída usando uma sessão admin ou dona."""
        from telethon.tl.functions.channels import GetParticipantRequest, EditBannedRequest
        from telethon.tl.types import ChannelParticipantAdmin, ChannelParticipantCreator, ChatBannedRights

        errors = []
        for name in self.sessions:
            try:
                client, peer = await self.peer(group, name)
                current = await client(GetParticipantRequest(peer, 'me'))
                participant = current.participant
                can_remove = isinstance(participant, ChannelParticipantCreator) or (
                    isinstance(participant, ChannelParticipantAdmin)
                    and getattr(getattr(participant, 'admin_rights', None), 'ban_users', False)
                )
                if not can_remove:
                    errors.append(f'{name}: sem permissão para banir membros')
                    continue

                found = removed = 0
                async for member in client.iter_participants(peer, limit=None):
                    if not getattr(member, 'deleted', False):
                        continue
                    found += 1
                    try:
                        await client(EditBannedRequest(
                            channel=peer,
                            participant=member,
                            banned_rights=ChatBannedRights(until_date=None, view_messages=True)
                        ))
                        removed += 1
                    except Exception as error:
                        errors.append(f'Não foi possível remover uma conta: {error}')
                return {'session': name, 'found': found, 'removed': removed, 'errors': errors}
            except Exception as error:
                errors.append(f'{name}: {error}')

        raise OwnershipValidationError(
            'Nenhuma sessão desta tarefa é dona ou administradora com permissão para banir membros.'
            + (f' Detalhe: {errors[-1]}' if errors else '')
        )

    async def promote_admin(self, group, username):
        client, peer = await self.peer(group, group['creator'])
        user = await client.get_input_entity('@' + username)
        if not getattr(user, 'user_id', None):
            raise ValueError('O administrador deve ser um usuário do Telegram')
        await grant_full_group_admin(client, peer, user, 'Administrador')

    async def repair_admins(self, group):
        client, peer = await self.peer(group, group['creator'])
        return await repair_group_admins(client, peer)

    async def transfer_ownership(self, group, username, password, before_send):
        from telethon import functions, utils
        from telethon.password import compute_check
        from telethon.tl.types import User, ChannelParticipantCreator, ChannelParticipantAdmin
        client, peer = await self.peer(group, group['creator'])
        current = await client(functions.channels.GetParticipantRequest(peer, 'me'))
        if not isinstance(current.participant, ChannelParticipantCreator):
            raise OwnershipValidationError('A sessão criadora não é mais dona deste grupo no Telegram.')
        target = await client.get_entity('@' + username)
        if not isinstance(target, User) or target.bot or target.deleted:
            raise OwnershipValidationError('O novo dono deve ser uma conta de usuário ativa, não um bot.')
        if target.id == current.participant.user_id:
            raise OwnershipValidationError('Este usuário já é o dono do grupo.')
        user = utils.get_input_user(target)
        member = await client(functions.channels.GetParticipantRequest(peer, user))
        if not isinstance(member.participant, ChannelParticipantAdmin):
            raise OwnershipValidationError('Adicione o novo dono como administrador do grupo no Telegram antes de transferir.')
        password_info = await client(functions.account.GetPasswordRequest())
        if not password_info.has_password:
            raise OwnershipValidationError('Ative a verificação em duas etapas da conta criadora no Telegram antes de transferir.')
        proof = compute_check(password_info, password)
        # New Telegram layers moved this method to messages. Keep older sessions/libraries supported.
        if hasattr(functions.messages, 'EditChatCreatorRequest'):
            request = functions.messages.EditChatCreatorRequest(peer=peer, user_id=user, password=proof)
        else:
            request = functions.channels.EditCreatorRequest(channel=peer, user_id=user, password=proof)
        # Record the immutable recipient before the irreversible request. Never save the password/proof.
        before_send(user.user_id, user.access_hash)
        await client(request)

    async def check_ownership(self, group, transfer):
        from telethon.tl.functions.channels import GetParticipantRequest
        from telethon.tl.types import InputUser, ChannelParticipantCreator
        from telethon.errors import UserNotParticipantError
        client, peer = await self.peer(group, group['creator'])
        try:
            target = await client(GetParticipantRequest(peer, InputUser(int(transfer['user_id']), int(transfer['access_hash']))))
            if isinstance(target.participant, ChannelParticipantCreator):
                return 'confirmed'
        except UserNotParticipantError:
            pass
        current = await client(GetParticipantRequest(peer, 'me'))
        return 'failed' if isinstance(current.participant, ChannelParticipantCreator) else 'unknown'

    async def delete_group(self, group, before_send):
        from telethon.tl.functions.channels import GetParticipantRequest, DeleteChannelRequest
        from telethon.tl.types import ChannelParticipantCreator
        client, peer = await self.peer(group, group['creator'])
        current = await client(GetParticipantRequest(peer, 'me'))
        if not isinstance(current.participant, ChannelParticipantCreator):
            raise OwnershipValidationError('A sessão criadora não é mais dona do grupo. A exclusão precisa ser feita pelo dono atual.')
        before_send()
        await client(DeleteChannelRequest(peer))

    async def source_page(self, client, peer, offset):
        """Read one page so a FloodWait cannot discard earlier pages."""
        from telethon.tl.types import Chat, InputPeerChat, ChannelParticipantsSearch
        from telethon.tl.functions.channels import GetParticipantsRequest
        if isinstance(peer, (Chat, InputPeerChat)):
            members = await client.get_participants(peer, limit=None) if offset == 0 else []
            return members, len(members)
        response = await client(GetParticipantsRequest(
            channel=peer, filter=ChannelParticipantsSearch(''), offset=offset, limit=200, hash=0))
        return response.users, len(response.participants)

    def blocked_sources_for(self, name):
        now = time.time()
        if name is not None:
            return [source for (source, account), until in list(self.source_reference_retry_at.items())
                    if account == name and until > now]
        names = list(self.sessions)
        return list(set.intersection(*(set(self.blocked_sources_for(account)) for account in names))) if names else []

    async def prepare_sources(self, store, cid, names):
        """Refresh imported sources before claims, including reference-exhausted leads."""
        with store.db() as conn:
            rows = conn.execute("""
                SELECT DISTINCT canonical.payload FROM campaign_leads selected
                JOIN leads lead ON lead.id=selected.lead_id
                JOIN leads canonical ON canonical.id=COALESCE(lead.canonical_id,lead.id)
                WHERE selected.campaign_id=?
            """, (cid,)).fetchall()
        samples = {}
        if not hasattr(self, 'source_reference_retry_at'):
            self.source_reference_retry_at = {}
        for row in rows:
            payload = json.loads(row['payload'])
            if payload.get('source_group_link') and str(payload.get('id', '')).isdigit():
                source = payload['source_group_link']
                if source not in samples or (payload.get('source_group_id') and not samples[source].get('source_group_id')):
                    samples[source] = payload
        ready = True
        prepared = 0
        for source, payload in samples.items():
            if payload.get('source_group_id'):
                self.source_group_ids[source] = payload['source_group_id']
            if store.get(cid)['status'] != 'running':
                return False
            owner = store.get_source_collector(cid, source)
            data_dir = os.path.dirname(store.path)
            stale_owner = owner if owner and owner not in names and owner not in self.sessions else None
            if owner and not stale_owner and (owner not in names or session_wait_until(data_dir, owner)):
                store.event_recent(cid, f'Coleta da origem aguardando a liberação da sessão {owner}. O progresso dessa conta permanece salvo.', seconds=300)
                ready = False
                continue
            candidates = [owner] if owner and not stale_owner else names
            name = next((candidate for candidate in candidates if source not in self.blocked_sources_for(candidate)
                         and not session_wait_until(data_dir, candidate)), None)
            if name is None:
                ready = False
                continue
            state = self.source_scan_state.get((source, name))
            if state and state.get('complete') and not stale_owner:
                continue
            if prepared:
                ready = False
                continue
            prepared += 1
            operation_lock = self.operation_locks.setdefault(name, asyncio.Lock())
            try:
                await asyncio.wait_for(operation_lock.acquire(), timeout=1)
            except TimeoutError:
                ready = False
                store.event_recent(cid, f'Coleta inicial aguardando a vez da conta {name}. As outras contas continuam; nenhuma conta livre está bloqueada por esta coleta.', seconds=60)
                continue
            try:
                client = await self.client(name)
                if stale_owner:
                    if not store.replace_source_collector(cid, source, stale_owner, name):
                        ready = False
                        continue
                    store.event_recent(cid, f'A sessão {stale_owner} saiu do conjunto de contas disponíveis da tarefa. A coleta da origem foi atribuída à sessão {name}, que usará as próprias referências.', seconds=300)
                    if state and state.get('complete'):
                        continue
                await self.resolve_lead(client, name, {**payload, '_collect_source_only': True})
            except Exception as error:
                # The sample may be absent while the remaining imported members
                # were successfully refreshed. Their references are still usable.
                state = self.source_scan_state.get((source, name))
                if isinstance(error, LeadReferenceInvalidError) and state and state.get('complete'):
                    continue
                ready = False
                data_dir = os.path.dirname(store.path)
                if isinstance(error, SourceReferenceInvalidError):
                    self.source_reference_retry_at[(source, name)] = time.time() + 300
                    store.event_recent(cid, f'Origem precisa de correção: {error} Contatos preservados; a coleta desta origem está bloqueada até a correção do endereço ou nova verificação em 5 minutos.', seconds=300)
                    continue
                if isinstance(error, SourceLookupPendingError):
                    cause = error.__cause__
                    if cause and type(cause).__name__ == 'FloodWaitError':
                        place_session_on_wait(data_dir, name, cause)
                    elif cause and transient_request(cause) and not sqlite_lock_error(cause):
                        place_session_on_wait(data_dir, name, cause,
                                              seconds_override=error.retry_after or 30)
                        clear_collector = getattr(self, 'clear_source_collector', None)
                        if clear_collector:
                            clear_collector(source, name)
                        store.event_recent(cid,
                            f'Sessão {name}: conexão instável durante a atualização dos hashes. '
                            'A conta fica temporariamente indisponível e outra sessão poderá retomar a coleta.',
                            seconds=60)
                    store.event_recent(cid, str(error), seconds=300)
                    continue
                if session_auth_error(error) is not None:
                    place_session_on_wait(data_dir, name, session_auth_error(error))
                elif frozen_account(error):
                    mark_session_frozen(data_dir, name)
                elif session_restriction(error):
                    place_session_on_wait(data_dir, name, error)
                store.event_recent(cid, f'Sessão {name}: coleta da origem não concluída ({type(error).__name__}: {str(error)[:240]}). Contatos preservados; outras contas e origens continuam enquanto esta coleta aguarda retomada.', seconds=60)
            finally:
                operation_lock.release()
        return ready

    async def resolve_lead(self, client, name, payload, refresh=False):
        from telethon import utils
        from telethon.tl.types import InputUser, PeerUser
        from telethon.tl.functions.contacts import ResolveUsernameRequest
        from telethon.errors import UserIdInvalidError, InputUserDeactivatedError, UsernameNotOccupiedError, UsernameInvalidError
        audit = getattr(self, 'audit', lambda message: None)
        expected = int(payload['id']) if str(payload.get('id') or '').isdigit() else None
        username_timed_out = False

        def checked(entity):
            if getattr(entity, 'deleted', False) is True:
                raise InputUserDeactivatedError(None)
            if getattr(entity, 'min', False) is True:
                raise LeadReferenceInvalidError('O Telegram retornou apenas uma referência parcial do usuário; ela não permite convites.')
            user = utils.get_input_user(entity)
            if not getattr(user, 'user_id', None) or not getattr(user, 'access_hash', None):
                raise LeadReferenceInvalidError('A sessão não obteve uma referência válida de usuário.')
            if expected and user.user_id != expected:
                raise LeadReferenceInvalidError('O username agora pertence a outro ID. Convite interrompido para não adicionar outra pessoa.')
            return user

        try:
            lookup = getattr(self, 'lookup_lead_reference', None)
            if expected and lookup and not refresh and not payload.get('_collect_source_only'):
                cached_hash = lookup(name, expected)
                if cached_hash:
                    audit(f'Sessão {name}: usando hash previamente coletado nesta sessão para o lead #{expected}.')
                    return checked(InputUser(expected, int(cached_hash)))
            username_key = (name, expected, str(payload.get('username') or '').strip().lower())
            if payload.get('username') and not payload.get('_collect_source_only') and time.time() >= self.username_retry_at.get(username_key, 0):
                username = payload['username'].strip().lstrip('@')
                if not refresh and not payload.get('_collect_source_only'):
                    try:
                        return checked(await asyncio.wait_for(client.get_input_entity(username), timeout=30))
                    except TimeoutError:
                        if not (expected or payload.get('phone')):
                            raise
                        # A timed-out username lookup need not consume the
                        # rest of the contact's budget if another reference exists.
                        self.username_retry_at[username_key] = time.time() + 30
                        username_timed_out = True
                        username = ''
                    except (ValueError, TypeError, KeyError, UserIdInvalidError):
                        audit(f'Sessão {name}: username ausente no cache local; consultando o Telegram diretamente.')
                else:
                    audit(f'Sessão {name}: atualizando o username diretamente no Telegram, sem reutilizar a referência rejeitada.')
                if username:
                    try:
                        resolved = await asyncio.wait_for(client(ResolveUsernameRequest(username)), timeout=30)
                    except (UsernameNotOccupiedError, UsernameInvalidError):
                        resolved = None
                    target_id = expected or getattr(getattr(resolved, 'peer', None), 'user_id', None)
                    for entity in (resolved.users if resolved else ()):
                        if entity.id == target_id:
                            return checked(entity)
                    # Keep searching the exported ID if the username changed.
                    self.username_retry_at[username_key] = time.time() + 300
                    audit(f'Sessão {name}: username não retornou o ID esperado; consultando o ID do contato.')
            if not refresh and not payload.get('_collect_source_only'):
                try:
                    reference = PeerUser(expected) if expected else payload.get('phone')
                    if reference:
                        return checked(await asyncio.wait_for(client.get_input_entity(reference), timeout=30))
                except (ValueError, TypeError, KeyError, UserIdInvalidError):
                    pass
            source = payload.get('source_group_link')
            scan_key = (source, name)
            if source and expected:
                if source in self.blocked_sources_for(name):
                    raise SourceReferenceInvalidError(self.source_reference_errors[scan_key])
                async with self.source_locks.setdefault(scan_key, asyncio.Lock()):
                    try:
                        scan_state = self.source_scan_state.get(scan_key)
                        if scan_state and scan_state.get('complete') and scan_state.get('session') == name and not refresh:
                            access_hash = (lookup(name, expected) if lookup else None) or scan_state.get('references', {}).get(expected)
                            if access_hash:
                                return checked(InputUser(expected, int(access_hash)))
                            raise LeadReferenceInvalidError(
                                f'O ID #{expected} não tem referência utilizável entre os membros disponibilizados pelo Telegram à sessão coletora {name}. A lista pode ser limitada por permissões ou membros ocultos.')
                        register = getattr(self, 'register_source_collector', None)
                        if register:
                            register(source, name)
                        progress = getattr(self, 'load_source_scan_progress', lambda source, name: {})(source, name) if not scan_state else {}
                        # A completed previous run is refreshed on the next run;
                        # interrupted scans keep their last committed page.
                        if progress.get('complete'):
                            progress = {}
                        retry_at = (scan_state or progress).get('retry_at', 0)
                        if time.time() < retry_at:
                            raise SourceLookupPendingError(
                                f'Sessão {name}: coleta da origem aguardando liberação do Telegram até {datetime.fromtimestamp(retry_at, BRASILIA_TIMEZONE).strftime("%d/%m/%Y %H:%M:%S")} BRT. Progresso preservado.', max(1, int(retry_at - time.time())))
                        if scan_state and scan_state.get('session') == name:
                            source_peer = scan_state['peer']
                        elif payload.get('source_group_id') or self.source_group_ids.get(source):
                            source_peer = await asyncio.wait_for(self.resolve_source_group(
                                client, source, source_id=payload.get('source_group_id') or self.source_group_ids[source]), timeout=60)
                        else:
                            source_peer = await asyncio.wait_for(self.resolve_source_group(client, source), timeout=60)
                        state = self.source_scan_state.setdefault(scan_key, {
                            'session': name, 'peer': source_peer, 'complete': False,
                            'offset': progress.get('offset', 0), 'refreshed': progress.get('refreshed', 0),
                            'retry_at': 0, 'references': {},
                        })
                        if state['session'] != name:
                            raise SourceLookupPendingError(
                                f'A sessão {state["session"]} está atualizando a origem; aguardando os hashes dessa sessão.', 5)
                        if refresh and state.get('complete'):
                            state.update(offset=0, refreshed=0, complete=False, references={})
                        state.setdefault('offset', 0)
                        state.setdefault('references', {})
                        save_progress = getattr(self, 'save_source_scan_progress', lambda source, name, state: None)
                        audit(f'Sessão {name}: coleta da origem em andamento; retomando a partir de {state["offset"]} membros processados.')
                        persist_many = getattr(self, 'persist_lead_references', None)
                        persist_one = getattr(self, 'persist_lead_reference', None)
                        for page_index in range(5):
                            if page_index and SOURCE_PAGE_INTERVAL:
                                await asyncio.sleep(SOURCE_PAGE_INTERVAL)
                            batch, received = await asyncio.wait_for(
                                self.source_page(client, state['peer'], state['offset']), timeout=60)
                            if not received:
                                state['complete'] = True
                                state['retry_at'] = 0
                                save_progress(source, name, state)
                                break
                            page_references = [(int(entity.id), entity.access_hash) for entity in batch
                                               if getattr(entity, 'id', None) and getattr(entity, 'access_hash', None)
                                               and not getattr(entity, 'min', False) and not getattr(entity, 'deleted', False)]
                            if persist_many and page_references:
                                state['refreshed'] += persist_many(name, page_references) or 0
                            elif persist_one:
                                for entity_id, access_hash in page_references:
                                    state['refreshed'] += bool(persist_one(name, entity_id, access_hash))
                            profiles = [(int(entity.id), getattr(entity, 'username', None)) for entity in batch
                                        if getattr(entity, 'id', None) and not getattr(entity, 'min', False) and not getattr(entity, 'deleted', False)]
                            getattr(self, 'persist_lead_profiles', lambda profiles: None)(profiles)
                            state['references'].update(page_references)
                            state['offset'] += received
                            save_progress(source, name, state)
                            found = state['references'].get(expected)
                            if found and not payload.get('_collect_source_only'):
                                audit(f'Sessão {name}: contato localizado na origem pelo ID; referência atualizada e pronta para convite.')
                                return checked(InputUser(expected, int(found)))
                        if not state['complete']:
                            raise SourceLookupPendingError(
                                f'Sessão {name}: coleta da origem em andamento; {state["offset"]} membros processados e {state["refreshed"]} contatos atualizados. A próxima página continuará do ponto salvo.', 2)
                        audit(f'Sessão {name}: coleta da origem concluída: {state["offset"]} membros processados e {state["refreshed"]} contatos da tarefa atualizados. Referências desta conta salvas; as demais contas continuam com referências próprias.')
                        found = (lookup(name, expected) if lookup else None) or state['references'].get(expected)
                        if found:
                            return checked(InputUser(expected, int(found)))
                        audit(f'Sessão {name}: coletou {state["refreshed"]} hashes; ID #{expected} não tem referência utilizável na lista disponibilizada pelo Telegram.')
                        release = getattr(self, 'release_source_collector', None)
                        if release:
                            release(source, name)
                        state.setdefault('absent_ids', set()).add(expected)
                        raise LeadReferenceInvalidError('O Telegram não disponibilizou uma referência utilizável deste contato no grupo de origem. Verifique membros ocultos e permissões da sessão coletora.')
                    except TimeoutError:
                        raise
                    except SourceReferenceInvalidError as error:
                        self.source_reference_retry_at[scan_key] = time.time() + 300
                        self.source_reference_errors[scan_key] = str(error)
                        raise
                    except (LeadReferenceInvalidError, InputUserDeactivatedError, SourceLookupPendingError):
                        raise
                    except Exception as error:
                        clear_collector = getattr(self, 'clear_source_collector', None)
                        if type(error).__name__ == 'FloodWaitError':
                            seconds = max(1, int(error.seconds)) + 2
                            state = self.source_scan_state.get(scan_key)
                            if state:
                                state['retry_at'] = time.time() + seconds
                                getattr(self, 'save_source_scan_progress', lambda source, name, state: None)(source, name, state)
                            until = datetime.fromtimestamp(time.time() + seconds, BRASILIA_TIMEZONE).strftime('%d/%m/%Y %H:%M:%S')
                            raise SourceLookupPendingError(
                                f'Sessão {name}: coleta da origem aguardando liberação do Telegram até {until} BRT. {state.get("offset", 0) if state else 0} membros já processados; a próxima página será retomada sem reiniciar a lista.', seconds) from error
                        if session_auth_error(error) or frozen_account(error) or session_restriction(error):
                            if clear_collector:
                                clear_collector(source, name)
                            self.source_scan_state.pop(scan_key, None)
                            raise
                        if transient_request(error) or sqlite_lock_error(error):
                            raise SourceLookupPendingError(
                                f'Consulta do grupo de origem interrompida ({type(error).__name__}: {str(error)[:180]}); a coleta será repetida antes dos convites.', 30) from error
                        # Preserve the actual failure; the next account may become collector.
                        if clear_collector:
                            clear_collector(source, name)
                        self.source_scan_state.pop(scan_key, None)
                        raise LeadReferenceInvalidError(
                            f'Não foi possível acessar/consultar o grupo de origem nesta sessão: {type(error).__name__}: {str(error)[:240]}'
                        ) from error
            if not refresh and expected and 'access_hash' in payload:
                # Ask Telegram to validate the exported reference before inviting.
                audit(f'Sessão {name}: validando o ID exportado nesta conta antes do convite.')
                try:
                    entity = await asyncio.wait_for(client.get_entity(InputUser(expected, int(payload['access_hash']))), timeout=30)
                    return checked(entity)
                except (ValueError, TypeError, KeyError, UserIdInvalidError):
                    audit(f'Sessão {name}: o hash exportado não foi aceito; consultando o grupo de origem para atualizar a referência.')

        except TimeoutError as error:
            raise SourceLookupPendingError('A consulta de identidade excedeu o prazo; o contato foi preservado e será tentado novamente após 30s.', 30) from error
        except (SourceLookupPendingError, SourceReferenceInvalidError):
            raise
        except LeadReferenceInvalidError as error:
            if username_timed_out:
                raise SourceLookupPendingError('A consulta de username demorou e as referências alternativas não resolveram o contato. Nova consulta em 30s.', 30) from error
            raise
        except (ValueError, TypeError, KeyError, UserIdInvalidError) as error:
            source = payload.get('source_group_link')
            source_error = f' Falha ao atualizar pela origem: {type(error).__name__}: {str(error)[:240]}' if source else ''
            raise LeadReferenceInvalidError(
                'Não foi possível obter um ID/access_hash válido nesta sessão. ' +
                ('A consulta pela origem também não forneceu uma referência válida.' if source else 'O arquivo pode ter sido extraído por outra conta; informe um username válido ou um hash válido para esta conta.') +
                source_error
            ) from error
        if username_timed_out:
            raise SourceLookupPendingError('A consulta de username demorou e as referências alternativas não resolveram o contato. Nova consulta em 30s.', 30)
        raise LeadReferenceInvalidError('Lead sem referência válida. Informe um username válido ou um hash válido para esta conta.')

    @contextual_invite
    async def invite(self, group, name, payload, reserve_identity):
        from telethon.tl.functions.channels import InviteToChannelRequest, GetParticipantRequest
        from telethon.tl.types import InputUser
        audit = getattr(self, 'audit', lambda message: None)
        prefix = f"Grupo {group['slot']} · sessão {name}" if 'slot' in group else f'Sessão {name}'
        reserve_identity.tracks_request_start = True
        reserve_identity.request_started = False
        reserve_identity.preparation_stage = 'conexão ou acesso ao grupo de destino'
        audit(f'{prefix}: conectando ao grupo e resolvendo a identidade do lead.')
        client, peer = await asyncio.wait_for(self.peer(group, name), timeout=30)
        reserve_identity.preparation_stage = 'consulta da identidade do contato'
        user = await self.resolve_lead(client, name, payload)
        user_id = getattr(user, 'user_id', None)
        if not user_id:
            raise LeadResolutionError('A referência não corresponde a um usuário do Telegram')
        if not reserve_identity(user_id):
            return None
        getattr(reserve_identity, 'record_reference', lambda user: None)(user)
        from telethon.errors import UserNotParticipantError, ParticipantIdInvalidError
        from telethon.tl.types import ChannelParticipantLeft, ChannelParticipantBanned

        async def is_member():
            try:
                response = await client(GetParticipantRequest(channel=peer, participant=user))
            except UserNotParticipantError:
                return False
            participant = response.participant
            return not isinstance(participant, ChannelParticipantLeft) and not (
                isinstance(participant, ChannelParticipantBanned) and participant.left
            )

        audit(f'{prefix}: verificando se o lead já participa do grupo.')
        reserve_identity.preparation_stage = 'consulta prévia de participação'
        # A participant lookup may reject a reference before the invitation.
        # That is not proof the invitation itself will fail. Only a confirmed
        # existing membership should prevent sending it.
        try:
            if await asyncio.wait_for(is_member(), timeout=30):
                return None
        except ParticipantIdInvalidError:
            audit(f'{prefix}: referência rejeitada na consulta prévia; resolvendo novamente antes de convidar.')
            reserve_identity.preparation_stage = 'atualização da identidade do contato'
            user = await self.resolve_lead(client, name, payload, refresh=True)
            getattr(reserve_identity, 'record_reference', lambda user: None)(user)
            if user.user_id != user_id:
                raise LeadReferenceInvalidError('A identidade mudou durante a atualização. Nenhum convite foi enviado.')
            try:
                if await asyncio.wait_for(is_member(), timeout=30):
                    return None
            except ParticipantIdInvalidError as error:
                raise LeadReferenceInvalidError('O Telegram rejeitou a referência mesmo após atualização nesta sessão. Nenhum convite foi enviado.') from error
        try:
            audit(f'{prefix}: enviando convite ao Telegram.')
            reserve_identity.request_started = True
            result = await client(InviteToChannelRequest(channel=peer, users=[user]))
        except Exception as error:
            if type(error).__name__ == 'UserIdInvalidError':
                reserve_identity.request_started = False
                reserve_identity.preparation_stage = 'atualização da referência rejeitada pelo Telegram'
                audit(f'{prefix}: convite rejeitado por referência inválida; atualizando a identidade uma única vez.')
                user = await self.resolve_lead(client, name, payload, refresh=True)
                getattr(reserve_identity, 'record_reference', lambda user: None)(user)
                if user.user_id != user_id:
                    raise LeadReferenceInvalidError('A identidade mudou durante a atualização; o convite não será reenviado.')
                reserve_identity.request_started = True
                result = await client(InviteToChannelRequest(channel=peer, users=[user]))
                if getattr(result, 'missing_invitees', []):
                    return False
                try:
                    return await is_member()
                except Exception as check_error:
                    raise InviteConfirmationError(f'Convite reenviado com referência atualizada; participação ainda não confirmada. Motivo: {type(check_error).__name__}: {check_error}') from check_error
            if not transient_request(error):
                raise
            # A lost response can still mean Telegram accepted the invitation.
            try:
                if await is_member():
                    return True
            except Exception:
                pass
            raise InviteConfirmationError(f'Resposta do convite perdida; participação ainda não confirmada. Motivo: {type(error).__name__}: {error}') from error
        if getattr(result, 'missing_invitees', []):
            return False
        audit(f'{prefix}: convite respondido; conferindo a participação no Telegram.')
        try:
            return await is_member()
        except Exception as error:
            raise InviteConfirmationError(f'Convite enviado, mas não foi possível confirmar a participação. Motivo: {type(error).__name__}: {error}') from error

    def confirmation_detail(self, delivery_id):
        return self.confirmation_details.get(delivery_id, '')

    async def check_delivery(self, group, delivery):
        from telethon import utils
        from telethon.tl.functions.channels import GetParticipantRequest, GetParticipantsRequest
        from telethon.tl.functions.contacts import ResolveUsernameRequest
        from telethon.tl.types import InputUser, PeerUser, ChannelParticipantLeft, ChannelParticipantBanned, ChannelParticipantsSearch
        from telethon.errors import UserNotParticipantError, UsernameNotOccupiedError, UsernameInvalidError
        raw_payload = delivery.get('lead_payload') or {}
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        except (ValueError, TypeError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        # Older failures occurred before reserve_identity stored resolved_id.
        # The imported immutable ID is usable for a read-only membership check.
        raw_uid = delivery.get('resolved_id') or payload.get('id')
        did = delivery.get('id')
        if not str(raw_uid or '').isdigit() or int(raw_uid) <= 0:
            self.confirmation_details[did] = 'Registro antigo sem ID utilizável para verificar a participação. Reimporte uma extração com ID e username válidos; nenhum convite foi reenviado.'
            return None
        uid = int(raw_uid)
        self.confirmation_details[did] = 'Verificação de participação ainda pendente; nenhum convite foi reenviado.'
        data_dir = self.paths.get('data_dir', '')
        audit = getattr(self, 'audit', lambda message: None)

        def checked_user(entity):
            if getattr(entity, 'deleted', False) is True or getattr(entity, 'min', False) is True:
                return None
            try:
                user = utils.get_input_user(entity)
            except (TypeError, ValueError):
                return None
            return user if getattr(user, 'user_id', None) == uid and getattr(user, 'access_hash', None) else None

        async def resolve_user(client, name, refresh=False):
            if not refresh:
                if name == delivery.get('session_name') and delivery.get('resolved_id') and delivery.get('resolved_hash'):
                    return InputUser(uid, int(delivery['resolved_hash']))
                own_hash = getattr(self, 'lookup_lead_reference', lambda name, uid: None)(name, uid)
                if own_hash:
                    return InputUser(uid, int(own_hash))
                # Exported hashes belong to the extracting Telegram account.
                # Reuse only when that same account is confirming the same ID.
                account_id = (self.sessions.get(name) or {}).get('user_id')
                extracted_by = payload.get('extracted_by_user_id')
                if (account_id and extracted_by and str(account_id) == str(extracted_by)
                        and str(payload.get('id')) == str(uid) and payload.get('access_hash')):
                    try:
                        return InputUser(uid, int(payload['access_hash']))
                    except (ValueError, TypeError):
                        pass
                try:
                    user = checked_user(await client.get_input_entity(PeerUser(uid)))
                    if user:
                        return user
                except (ValueError, TypeError, KeyError):
                    pass
            username = str(payload.get('username') or '').strip().lstrip('@')
            if username:
                try:
                    response = await client(ResolveUsernameRequest(username))
                except (UsernameNotOccupiedError, UsernameInvalidError):
                    self.confirmation_details[did] = 'O username da lista não está disponível. A verificação precisa de uma referência atual para o mesmo ID; nenhum convite foi reenviado.'
                    return None
                for entity in response.users:
                    user = checked_user(entity)
                    if user:
                        return user
                self.confirmation_details[did] = 'O username atual não corresponde ao ID importado. Atualize a extração deste contato; nenhum convite foi reenviado para outra pessoa.'
            return None

        async def inspect(name):
            client, peer = await self.peer(group, name)
            user = await resolve_user(client, name)
            if user is None:
                if self.confirmation_details[did].startswith('Verificação de participação ainda pendente'):
                    self.confirmation_details[did] = 'Esta conta não possui referência utilizável para o ID importado. A consulta parcial dos membros não comprova ausência; nenhum convite foi reenviado.'
                # Share bounded, incremental scans between pending deliveries.
                # Repeating a full group extraction for every unresolved user
                # occupies the account and can trigger participant FloodWait.
                key = (group.get('channel_id') or group['id'], name)
                now = time.monotonic()
                scan = self.confirmation_member_pages.setdefault(key, {
                    'next_at': 0, 'offset': 0, 'seen': {}})
                scan['seen'] = {member_id: expiry for member_id, expiry in scan['seen'].items() if expiry > now}
                if now >= scan['next_at']:
                    # Reserve the interval before the request, including on
                    # timeout/failure, so the next delivery cannot repeat it.
                    scan['next_at'] = now + 60
                    page = await client(GetParticipantsRequest(
                        channel=peer, filter=ChannelParticipantsSearch(''),
                        offset=scan['offset'], limit=200, hash=0))
                    for member in page.participants:
                        if isinstance(member, ChannelParticipantLeft) or (
                                isinstance(member, ChannelParticipantBanned) and member.left):
                            continue
                        member_id = getattr(member, 'user_id', None) or getattr(getattr(member, 'peer', None), 'user_id', None)
                        if member_id:
                            scan['seen'][member_id] = now + 300
                    scan['offset'] = scan['offset'] + len(page.participants) if len(page.participants) == 200 else 0
                if uid in scan['seen']:
                    return True
                # A missing identity in a possibly hidden/partial list does
                # not prove absence. Only GetParticipant can release a resend.
                return None
            try:
                result = await client(GetParticipantRequest(peer, user))
            except UserNotParticipantError:
                return False
            except Exception as error:
                if type(error).__name__ not in {'UserIdInvalidError', 'ParticipantIdInvalidError'}:
                    raise
                user = await resolve_user(client, name, refresh=True)
                if user is None:
                    return None
                try:
                    result = await client(GetParticipantRequest(peer, user))
                except UserNotParticipantError:
                    return False
            participant = result.participant
            return not isinstance(participant, ChannelParticipantLeft) and not (
                isinstance(participant, ChannelParticipantBanned) and participant.left)

        candidates = list(dict.fromkeys([delivery.get('session_name'), group['creator'], *self.sessions]))
        candidates = [name for name in candidates
                      if name and name in self.sessions and not session_wait_until(data_dir, name)]
        if not candidates:
            self.confirmation_details[did] = 'Nenhuma conta disponível para verificar a participação. Revise as autorizações e os prazos de espera; nenhum convite foi reenviado.'
            return None
        if candidates:
            rotations = getattr(self, '_delivery_check_offsets', None)
            if rotations is None:
                rotations = self._delivery_check_offsets = {}
            key = (group.get('id'), delivery.get('id', uid))
            start = rotations.get(key, 0) % len(candidates)
            candidates = candidates[start:] + candidates[:start]
        async def inspect_account(name):
            def unavailable():
                return session_wait_until(data_dir, name) or time.monotonic() < self.confirmation_account_retry.get(name, 0)
            if unavailable():
                raise ConfirmationAccountUnavailable()
            lock = self.operation_locks.setdefault(name, asyncio.Lock())
            try:
                await asyncio.wait_for(lock.acquire(), timeout=.05)
            except TimeoutError:
                raise ConfirmationAccountBusy() from None
            try:
                # Other pending checks may have suspended this account while
                # this coroutine was waiting for the same operation lock.
                if unavailable():
                    raise ConfirmationAccountUnavailable()
                return await asyncio.wait_for(inspect(name), timeout=CONFIRMATION_ACCOUNT_TIMEOUT)
            finally:
                lock.release()

        tried = 0
        for name in candidates:
            try:
                result = await inspect_account(name)
                tried += 1
                if result is not None:
                    self.confirmation_details.pop(did, None)
                    return result
            except ConfirmationAccountBusy:
                self.confirmation_details[did] = 'Contas ocupadas com outras operações. A verificação será retomada quando uma conta ficar disponível.'
                continue
            except ConfirmationAccountUnavailable:
                if self.confirmation_details[did].startswith('Verificação de participação ainda pendente'):
                    self.confirmation_details[did] = 'Contas temporariamente indisponíveis para consulta. Aguardando o prazo de recuperação; nenhum convite foi reenviado.'
                continue
            except Exception as error:
                tried += 1
                self.confirmation_details[did] = f'Não foi possível verificar a participação nesta rodada: {type(error).__name__}: {str(error)[:200]}. Nenhum convite foi reenviado.'
                if session_auth_error(error):
                    if data_dir:
                        place_session_on_wait(data_dir, name, session_auth_error(error))
                    self.confirmation_account_retry[name] = time.monotonic() + 300
                    audit(f'Sessão {name}: autorização indisponível durante a confirmação ({type(session_auth_error(error)).__name__}: {str(session_auth_error(error))[:180]}); reconecte esta conta. Outras contas disponíveis continuarão.')
                elif frozen_account(error):
                    if data_dir:
                        mark_session_frozen(data_dir, name)
                    audit(f'Sessão {name}: congelada pelo Telegram durante a confirmação; outra sessão verificará o mesmo grupo sem reenviar o convite.')
                elif session_restriction(error):
                    if data_dir:
                        place_session_on_wait(data_dir, name, error)
                    audit(f'Sessão {name}: em espera do Telegram durante a confirmação; a conta respeitará o prazo e outra conta disponível poderá verificar o resultado.')
                else:
                    if transient_request(error):
                        self.confirmation_account_retry[name] = time.monotonic() + 30
                        if data_dir and not sqlite_lock_error(error):
                            place_session_on_wait(data_dir, name, error, seconds_override=30)
                    audit(f'Sessão {name}: consulta de confirmação indisponível ({type(error).__name__}: {str(error)[:200] or "prazo de resposta excedido"}); verificando por outra conta disponível.')
            if tried >= 3:
                if candidates:
                    rotations[key] = (start + 3) % len(candidates)
                break
        return None

    async def close(self):
        for client in self.clients.values():
            await client.disconnect()


class CampaignConnectionPool:
    """One Telegram event loop and connection pool per user across campaigns."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.loop.set_exception_handler(observe_asyncio_error)
        self.clients = {}
        self.client_locks = {}
        self.members = {}
        self.guard = threading.RLock()
        self.operation_locks = {}
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def attach(self, gateway):
        with self.guard:
            self.members[id(gateway)] = gateway
            if hasattr(gateway, 'clients'):
                gateway.clients = self.clients
                gateway.client_locks = self.client_locks
                gateway.operation_locks = self.operation_locks
        return SharedCampaignGateway(self, gateway)

    async def execute(self, gateway, method, args, kwargs):
        if method == 'close':
            with self.guard:
                if id(gateway) not in self.members:
                    return
                self.members.pop(id(gateway))
                reserved = set().union(*(set(getattr(item, 'sessions', {})) for item in self.members.values()))
            lock_names = sorted(name for name in self.clients if name not in reserved)
        elif method in {'prepare_sources', 'check_delivery'}:
            lock_names = []
        elif method == 'member_count' and args and isinstance(args[0], dict) and args[0].get('creator'):
            lock_names = [args[0]['creator']]
        elif method in {'invite', 'warm', 'peer'} and len(args) > 1 and isinstance(args[1], str):
            lock_names = [args[1]]
        elif method == 'client' and args and isinstance(args[0], str):
            lock_names = [args[0]]
        else:
            lock_names = sorted(getattr(gateway, 'sessions', {})) or ['__unknown_account__']
        async with AsyncExitStack() as stack:
            for name in lock_names:
                await stack.enter_async_context(self.operation_locks.setdefault(name, asyncio.Lock()))
            if method == 'close':
                with self.guard:
                    reserved = set().union(*(set(getattr(item, 'sessions', {})) for item in self.members.values()))
                if not hasattr(gateway, 'clients'):
                    await gateway.close()
                    return
                # A paused task must not disconnect accounts used by another task.
                for name in list(self.clients):
                    if name not in reserved:
                        client = self.clients.pop(name)
                        await client.disconnect()
                return
            return await getattr(gateway, method)(*args, **kwargs)


class SharedCampaignGateway:
    def __init__(self, pool, gateway):
        object.__setattr__(self, '_pool', pool)
        object.__setattr__(self, '_gateway', gateway)

    def __setattr__(self, name, value):
        setattr(self._gateway, name, value)

    def __getattr__(self, name):
        value = getattr(self._gateway, name)
        if not asyncio.iscoroutinefunction(value):
            return value

        async def invoke(*args, **kwargs):
            future = asyncio.run_coroutine_threadsafe(
                self._pool.execute(self._gateway, name, args, kwargs), self._pool.loop)
            return await asyncio.wrap_future(future)
        return invoke


class ConfirmationAccountBusy(Exception):
    pass


class ConfirmationAccountUnavailable(Exception):
    pass


class GroupAccessError(ValueError):
    pass


class InviteConfirmationError(ValueError):
    pass


class SourceLookupPendingError(Exception):
    def __init__(self, message, retry_after=60):
        super().__init__(message)
        self.retry_after = retry_after


class LeadResolutionError(ValueError):
    pass


class LeadReferenceInvalidError(LeadResolutionError):
    pass


class SourceReferenceInvalidError(LeadResolutionError):
    retry_after = 300


class OwnershipValidationError(ValueError):
    pass


def ownership_error(error):
    """Return user-facing errors without echoing credentials or request contents."""
    kind = type(error).__name__
    messages = {
        'PasswordHashInvalidError': 'Senha de verificação em duas etapas incorreta.',
        'PasswordMissingError': 'Ative a verificação em duas etapas da conta criadora no Telegram.',
        'SrpIdInvalidError': 'A verificação de senha expirou. Consulte o resultado antes de tentar novamente.',
        'ChatAdminRequiredError': 'A sessão precisa ser dona do grupo e o destinatário deve ser administrador.',
        'UserNotParticipantError': 'Adicione o destinatário como administrador do grupo antes de transferir.',
        'UserCreatorError': 'Confira no Telegram quem é o dono atual do grupo.',
        'UsernameNotOccupiedError': 'O @username informado não foi encontrado no Telegram.',
        'UsernameInvalidError': 'Informe um @username válido para o novo dono.',
        'UserIdInvalidError': 'O Telegram não aceitou o usuário informado como novo dono.',
        'ChannelPrivateError': 'A sessão criadora não tem acesso a este grupo.',
        'AuthKeyUnregisteredError': 'A sessão criadora não está autorizada. Conecte a conta novamente.',
        'SessionRevokedError': 'A sessão criadora foi revogada. Conecte a conta novamente.',
    }
    if kind in {'PasswordTooFreshError', 'SessionTooFreshError', 'FloodWaitError'}:
        seconds = max(1, int(getattr(error, 'seconds', 0)))
        return f'O Telegram exige uma espera antes desta operação. Tente novamente em {seconds} segundos.'
    if isinstance(error, OwnershipValidationError):
        return str(error)
    return messages.get(kind, 'Não foi possível confirmar a transferência. Consulte o resultado antes de tentar novamente.')


async def parallel_group_additions(store, cid, group, gateway, names, settings):
    """One coroutine per account; SQLite reserves each lead and quota atomically."""
    data_dir = os.path.dirname(store.path)
    gid = group['id']
    attempts = 0
    owned_deliveries = {}
    claim_gate = asyncio.Lock()
    if not hasattr(gateway, 'session_failures'):
        gateway.session_failures = {}
        gateway.session_retry_at = {}
        gateway.group_session_rejections = {}
    failures = gateway.session_failures
    retry_at = gateway.session_retry_at
    rejected = gateway.group_session_rejections.setdefault(gid, {})

    def reject_session(name, reason):
        rejected[name] = reason
        store.event(cid, f"Grupo {group['slot']}: sessão {name} sem acesso/permissão neste grupo ({reason}); as outras sessões continuarão tentando.")
        if all(candidate in rejected for candidate in names):
            message = '[ACESSO] Nenhuma sessão disponível conseguiu acesso/permissão neste grupo; isso não confirma que o grupo foi excluído ou banido. ' + '; '.join(f'{candidate}: {detail}' for candidate, detail in rejected.items())
            store.group_update(gid, status='error', error=message[:1000])
            store.event(cid, f"Grupo {group['slot']}: marcado com erro; seguindo para o próximo grupo disponível. {message}")

    def record_failure(name):
        failures[name] = failures.get(name, 0) + 1
        if failures[name] >= 3:
            failures[name] = 0
            retry_at[name] = time.time() + 60
            store.event(cid, f"Sessão {name}: 3 falhas consecutivas; retirada da rodada por 60s. As demais sessões continuam simultaneamente. Depois do prazo, esta sessão será testada novamente.")

    active_until = 0.0
    active_result = False

    def active():
        # Full reservations are temporary while other requests are in flight.
        # The claim transaction still checks the live status and quota before
        # reserving. Share this read across accounts checking progress.
        nonlocal active_until, active_result
        now = time.monotonic()
        if now < active_until:
            return active_result
        active_result = read_active()
        active_until = now + 0.25
        return active_result

    def read_active():
        with store.db() as conn:
            current = conn.execute('SELECT g.status,g.daily_limit,c.status AS campaign_status FROM groups g JOIN campaigns c ON c.id=g.campaign_id WHERE g.id=? AND g.current=1', (gid,)).fetchone()
            if not current or current['status'] != 'ready' or current['campaign_status'] != 'running':
                return False
            scope = group['slot'] if settings['limit_scope'] == 'group' else 0
            cycle, _ = store.quota_cycle(conn, cid, scope)
            clause = ' AND slot=?' if scope else ''
            params = (cid, cycle, scope) if scope else (cid, cycle)
            usage = conn.execute("SELECT COALESCE(sum(status IN ('added','sending')),0) AS used,sum(status='added') AS added,sum(status='sending') AS sending FROM deliveries WHERE campaign_id=? AND day=? AND status IN ('added','sending','unknown')" + clause, params).fetchone()
            limit = current['daily_limit'] if scope else settings['daily_limit']
            return (usage['added'] or 0) < limit and (usage['used'] < limit or (usage['sending'] or 0) > 0)

    def in_flight():
        # Only requests owned by this execution can free slots. A database row
        # left by an interrupted execution is not an active coroutine.
        return bool(owned_deliveries)

    async def account(name):
        nonlocal attempts
        while active():
            if name in frozen_sessions(data_dir):
                store.event_recent(cid, f'Sessão {name}: conta congelada pelo Telegram; suspensa até revisão no aplicativo oficial. Não há retomada automática em 24h.', seconds=300)
                return
            if name in rejected:
                return
            if time.time() < retry_at.get(name, 0):
                store.event_recent(cid, f"Grupo {group['slot']}: sessão {name} em pausa temporária por mais {max(1, int(retry_at[name] - time.time()))}s. A retomada é automática.", seconds=60)
            while active() and time.time() < retry_at.get(name, 0):
                await asyncio.sleep(1)
            if not active():
                return
            if session_wait_until(data_dir, name):
                # A restricted account must leave this batch immediately. Waiting
                # here ties up one worker per flooded session and can make a large
                # pool look stalled while healthy accounts still have work.
                store.event_recent(cid, f'Sessão {name}: em espera do Telegram; saiu desta tentativa. As demais sessões continuam.', seconds=300)
                return
            async with claim_gate:
                delivery, reason = await asyncio.to_thread(store.claim, cid, gid, diagnose=True, session_name=name,
                                                           blocked_sources=getattr(gateway, 'blocked_sources_for', lambda name: [])(name))
            if not delivery:
                if in_flight():
                    # No global batch barrier: any idle account can take the
                    # next slot without waiting for a slow account to finish.
                    await asyncio.sleep(0.2)
                    continue
                store.group_wait_event(cid, group['slot'], reason)
                return
            owned_deliveries[delivery['id']] = name
            if store.get(cid)['status'] != 'running':
                store.finish(delivery['id'], 'retry', 'Pausa solicitada antes do envio do convite.')
                return
            attempts += 1
            prefix = f"Grupo {group['slot']}: sessão {name} · lead #{delivery['lead_id']}"
            store.event(cid, f'{prefix}: iniciando adição simultânea.')
            reservation = store.reservation(delivery['id'], name)
            if isinstance(getattr(gateway, '_gateway', gateway), TelegramCampaignGateway):
                reservation.tracks_request_start = True
                reservation.request_started = False
                reservation.preparation_stage = 'espera pela conexão da sessão'
            try:
                added = await asyncio.wait_for(gateway.invite(group, name, delivery['payload'], reservation), timeout=120)
            except Exception as error:
                if (transient_request(error) or sqlite_lock_error(error)) and getattr(reservation, 'tracks_request_start', False) and not reservation.request_started:
                    stage = getattr(reservation, 'preparation_stage', 'preparação do convite')
                    detail = ' '.join(str(error).split())[:160] or 'tempo limite excedido'
                    store.defer_reference(delivery['id'], f'{stage}: {type(error).__name__}: {detail}', 30, session_name=name)
                    owned_deliveries.pop(delivery['id'], None)
                    retry_at[name] = time.time() + 30
                    store.event_recent(cid, f"Grupo {group['slot']}: sessão {name} em espera por 30s antes de nova consulta ({stage}; {type(error).__name__}: {detail}). Nenhum convite foi enviado.", seconds=60)
                    continue
                if frozen_account(error):
                    mark_session_frozen(data_dir, name)
                    store.finish(delivery['id'], 'unknown' if isinstance(error, InviteConfirmationError) else 'retry', 'Conta congelada pelo Telegram; sessão suspensa para revisão.')
                    store.event(cid, f'{prefix}: conta congelada pelo Telegram (FROZEN_METHOD_INVALID). Sessão suspensa para revisão no aplicativo oficial; nenhum prazo de liberação foi presumido.')
                    return
                if isinstance(error, (SourceLookupPendingError, SourceReferenceInvalidError)):
                    delay = getattr(error, 'retry_after', 300)
                    if isinstance(error, SourceLookupPendingError):
                        if type(error.__cause__).__name__ == 'FloodWaitError':
                            place_session_on_wait(data_dir, name, error.__cause__)
                        store.defer_reference(delivery['id'], error, max(30, delay) if delay else 0, session_name=name)
                    else:
                        store.finish(delivery['id'], 'retry', str(error))
                    owned_deliveries.pop(delivery['id'], None)
                    store.event_recent(cid, f'{prefix}: {error} Contato adiado; esta conta seguirá para outros contatos. Retomada automática após o prazo.', seconds=60)
                    continue
                if isinstance(error, LeadReferenceInvalidError) or type(error).__name__ == 'UserIdInvalidError':
                    store.reference_failed(delivery['id'], name, settings['sessions'], error)
                    owned_deliveries.pop(delivery['id'], None)
                    record_failure(name)
                    continue
                if type(error).__name__ in {'ChatAdminRequiredError', 'ChatWriteForbiddenError', 'ChannelPrivateError', 'UserBannedInChannelError'}:
                    store.finish(delivery['id'], 'retry', str(error))
                    reject_session(name, f'{type(error).__name__}: {error}')
                    return
                if session_auth_error(error) is not None:
                    cause = session_auth_error(error)
                    failed_name = auth_session_name(error, name)
                    place_session_on_wait(data_dir, failed_name, cause)
                    store.finish(delivery['id'], 'retry', f'{type(cause).__name__}: {cause}')
                    retry_at[failed_name] = time.time() + 300
                    store.event(cid, f'Sessão {failed_name}: falha de autorização ({type(cause).__name__}). Reconecte esta conta; se a chave foi duplicada, pare o uso simultâneo da mesma sessão em outros servidores. Sessão suspensa até reconexão e validação bem-sucedida. Grupo {group["slot"]} preservado; isso não indica queda do grupo.')
                    return
                if isinstance(error, GroupAccessError) or expired_group_invite(error):
                    store.finish(delivery['id'], 'retry', str(error))
                    store.group_update(gid, status='error', error=('[ACESSO] ' + str(error))[:1000])
                    store.event(cid, f'{prefix}: entrada no grupo bloqueada antes de enviar o convite ao lead. O lead foi preservado para nova tentativa. {error}')
                    return
                if session_restriction(error):
                    until = place_session_on_wait(data_dir, name, error)
                    store.finish(delivery['id'], 'retry', f'{type(error).__name__}: {error}')
                    store.event(cid, f"{prefix}: Telegram colocou esta sessão em espera até {brasilia_time(until, '%d/%m/%Y %H:%M:%S')} BRT. O contato foi preservado; outras sessões continuam.")
                    owned_deliveries.pop(delivery['id'], None)
                    if len(names) == 1:
                        while active() and session_wait_until(data_dir, name):
                            await asyncio.sleep(1)
                        continue
                    return
                definite = type(error).__name__ in {
                    'LeadResolutionError', 'LeadReferenceInvalidError', 'SourceReferenceInvalidError', 'UserPrivacyRestrictedError', 'UserNotMutualContactError',
                    'InputUserDeactivatedError', 'UserIdInvalidError', 'UserNotParticipantError',
                    'UsernameNotOccupiedError', 'UsernameInvalidError', 'UserChannelsTooMuchError',
                    'UserKickedError', 'UserBannedInChannelError', 'UserBotError'}
                store.finish(delivery['id'], 'failed' if definite else 'unknown', str(error), error_kind=type(error).__name__)
                store.event(cid, f"{prefix}: {'não adicionado' if definite else 'sem confirmação'} ({type(error).__name__}: {error}).")
                record_failure(name)
            else:
                status = 'skipped' if added is None else ('added' if added else 'failed')
                store.finish(delivery['id'], status, 'Identidade já utilizada' if added is None else '' if added else 'Telegram não permitiu adicionar este lead')
                store.event(cid, f"{prefix}: {'adicionado e confirmado' if added else 'ignorado por duplicidade' if added is None else 'não adicionado pelo Telegram'}.")
                if added is False:
                    record_failure(name)
                else:
                    failures[name] = 0
            owned_deliveries.pop(delivery['id'], None)
            if not active():
                return
            delay = random.randint(settings.get('delay_min', 60), settings.get('delay_max', 60))
            store.event(cid, f'{prefix}: intervalo individual de {delay}s antes da próxima tentativa desta sessão.')
            end = time.monotonic() + delay
            while active() and time.monotonic() < end:
                await asyncio.sleep(min(1, max(0, end - time.monotonic())))

    async def run_account(name):
        try:
            await account(name)
        finally:
            # Any abrupt exit after claim is uncertain, never a safe resend.
            stranded = [did for did, owner in owned_deliveries.items() if owner == name]
            if stranded:
                with store.db() as conn:
                    for did in stranded:
                        conn.execute("UPDATE deliveries SET status='unknown',error='Executor interrompido após reservar o lead; resultado será reconciliado.' WHERE id=? AND status='sending'", (did,))
                        owned_deliveries.pop(did, None)

    # Always drain in-flight requests before changing group or closing clients.
    session_waits = {item['name'] for item in session_wait_details(data_dir, names)}
    available_names = [name for name in names if name not in session_waits]
    for name in sorted(session_waits):
        store.event_recent(cid, f'Sessão {name}: em espera do Telegram; fora desta tentativa. As sessões disponíveis seguem trabalhando.', seconds=300)
    batch = asyncio.gather(*(run_account(name) for name in available_names), return_exceptions=True)
    try:
        results = await batch
    finally:
        if not batch.done():
            batch.cancel()
            await asyncio.gather(batch, return_exceptions=True)
    for name, result in zip(available_names, results):
        if isinstance(result, BaseException):
            store.event(cid, f"Grupo {group['slot']}: executor da sessão {name} interrompido ({type(result).__name__}). Confira os resultados pendentes antes de reenviar.")

    return attempts


async def campaign_loop(store, cid, gateway):
    settings = store.get(cid)['settings']
    names = settings['sessions']
    if isinstance(getattr(gateway, '_gateway', gateway), TelegramCampaignGateway):
        def audit(message):
            context = INVITE_LOG_CONTEXT.get()
            if context and context.get('lead_id') and context.get('slot'):
                message = f'Grupo {context["slot"]}: sessão {context["session"]} · lead #{context["lead_id"]}: {message}'
            store.event(cid, message)
        gateway.audit = audit
        gateway.persist_group = lambda gid, **values: store.group_update(gid, **values)
        gateway.persist_lead_reference = lambda session_name, telegram_id, access_hash: store.update_lead_access_hash(
            cid, session_name, telegram_id, access_hash)
        gateway.persist_lead_references = lambda session_name, references: store.update_lead_access_hashes(
            cid, session_name, references)
        gateway.persist_lead_profiles = lambda profiles: store.update_lead_profiles(cid, profiles)
        gateway.lookup_lead_reference = lambda session_name, telegram_id: store.lookup_lead_access_hash(
            cid, session_name, telegram_id)
        gateway.load_source_scan_progress = lambda source, session_name: store.source_scan_progress(cid, source, session_name)
        gateway.save_source_scan_progress = lambda source, session_name, state: store.save_source_scan_progress(cid, source, session_name, state)
        gateway.register_source_collector = lambda source, session_name: store.register_source_collector(
            cid, source, session_name)
        gateway.get_source_collector = lambda source: store.get_source_collector(cid, source)
        gateway.clear_source_collector = lambda source, session_name: store.clear_source_collector(
            cid, source, session_name)
        gateway.release_source_collector = lambda source, session_name: store.release_source_collector(
            cid, source, session_name)
    turn = 0
    warm_failures = {}
    next_confirmation_check = {}
    last_confirmation_id = {}
    confirmation_group_cursor = 0
    data_dir = os.path.dirname(store.path)
    store.event_recent(cid, f'Executor da tarefa iniciado: {len(names)} sessão(ões) configurada(s). O histórico mostrará cada adição ou motivo de espera.', seconds=30)

    async def wait(seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end and store.get(cid)['status'] == 'running':
            await asyncio.sleep(min(1, end - time.monotonic()))

    try:
        while store.get(cid)['status'] == 'running':
            worked = False
            had_work = False
            groups = store.groups(cid)
            reconciling_only = any(group['unconfirmed'] for group in groups) and store.current_base_exhausted(cid, names, ignore_unknown=True)
            if reconciling_only:
                pending_total = sum(group['unconfirmed'] for group in groups)
                store.event_recent(cid, f'Verificando resultados anteriores: esta lista não tem contatos novos disponíveis; {pending_total} participações ainda precisam de confirmação no Telegram. A tarefa não reenviará contatos incertos. Importe novos contatos para iniciar novas adições.', seconds=60)
            # Counting twenty destinations must not put twenty serial network
            # waits ahead of every invitation. Bound the entire monitoring pass.
            if hasattr(gateway, 'member_count'):
                monitored = [group for group in groups if group['channel_id'] and group['status'] in {'ready', 'warming'}]
                if monitored:
                    store.event_recent(cid, f'Verificando acesso e contagem de {len(monitored)} grupos; preparando a próxima ação da tarefa.', seconds=60)
                    try:
                        await asyncio.wait_for(asyncio.gather(*(store.refresh_member_count(group, gateway) for group in monitored)), timeout=GROUP_MONITOR_TIMEOUT)
                    except TimeoutError:
                        store.event_recent(cid, 'A atualização das contagens demorou; as últimas contagens foram mantidas e a execução seguirá sem aguardar todas as consultas.', seconds=60)
                groups = store.groups(cid)
            due_confirmations = [group['id'] for group in groups
                                 if group['unconfirmed'] and time.time() >= next_confirmation_check.get(group['id'], 0)]
            confirmation_target = None
            if due_confirmations:
                for offset in range(len(groups)):
                    index = (confirmation_group_cursor + offset) % len(groups)
                    if groups[index]['id'] in due_confirmations:
                        confirmation_target = groups[index]['id']
                        confirmation_group_cursor = (index + 1) % len(groups)
                        break
            if settings['limit_scope'] == 'group':
                # Try unfinished healthy groups in order. The first one that can
                # actually reserve work keeps priority; an exhausted lead pool
                # must not prevent a later group from using its own scope.
                groups = [group for group in groups
                          if group['status'] != 'error' and group['today_added'] < group['daily_limit']]
            for group in groups:
                if store.get(cid)['status'] != 'running':
                    break
                gid = group['id']
                if group['status'] == 'error':
                    store.event_recent(cid, f"Grupo {group['slot']}: ignorado por erro ({group['error']}). A tarefa seguirá com o próximo grupo disponível.")
                    continue
                if group['unconfirmed'] or (settings['limit_scope'] == 'group' and group['today'] >= group['daily_limit']) or (settings['limit_scope'] == 'task' and group['today'] > group['today_added']):
                    if (gid == confirmation_target or not group['unconfirmed']) and time.time() >= next_confirmation_check.get(gid, 0) and hasattr(gateway, 'check_delivery'):
                        next_confirmation_check[gid] = time.time() + 60
                        with store.db() as conn:
                            cycle, _ = store.quota_cycle(conn, cid, group['slot'] if settings['limit_scope'] == 'group' else 0)
                            conn.execute("UPDATE deliveries SET status='unknown',error='Reserva sem executor ativo; aguardando reconciliação sem reenvio.' WHERE group_id=? AND day=? AND status='sending'", (gid, cycle))
                        with store.db() as conn:
                            pending = [dict(row) for row in conn.execute(
                                """SELECT d.*, canonical.payload AS lead_payload FROM deliveries d
                                   JOIN leads original ON original.id=d.lead_id
                                   JOIN leads canonical ON canonical.id=COALESCE(original.canonical_id,original.id)
                                   WHERE d.group_id=? AND d.status='unknown' ORDER BY d.id""", (gid,))]
                        pending_count = len(pending)
                        previous_id = last_confirmation_id.get(gid, 0)
                        cursor = next((index for index, row in enumerate(pending) if row['id'] > previous_id), 0)
                        if pending:
                            cursor %= pending_count
                            pending = (pending + pending)[cursor:cursor + min(10, pending_count)]
                            store.event_recent(cid, f"Grupo {group['slot']}: verificando {len(pending)} de {pending_count} contatos sem confirmação. Só serão reenviados se o Telegram confirmar que não estão no grupo.", seconds=60)

                        # These checks use the same account pool. Running ten
                        # together makes them report each other's locks as busy.
                        # Bound the complete round, not ten serial timeouts.
                        deadline = time.monotonic() + CONFIRMATION_TIMEOUT
                        unresolved = 0
                        busy_checks = 0
                        for delivery in pending:
                            if store.get(cid)['status'] != 'running':
                                break
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            try:
                                confirmed = await asyncio.wait_for(gateway.check_delivery(group, delivery), timeout=remaining)
                            except Exception as error:
                                store.event_recent(cid, f"Grupo {group['slot']}: consulta de confirmação indisponível ({type(error).__name__}: {str(error)[:200]}).")
                                confirmed = None
                            last_confirmation_id[gid] = delivery['id']
                            if confirmed is None:
                                unresolved += 1
                                detail = getattr(gateway, 'confirmation_detail', lambda did: '')(delivery['id'])
                                if detail:
                                    store.finish(delivery['id'], 'unknown', detail)
                                    if detail.startswith(('Contas ocupadas', 'Nenhuma conta disponível', 'Contas temporariamente indisponíveis')):
                                        busy_checks += 1
                                    else:
                                        store.event_recent(cid, f"Grupo {group['slot']}: lead #{delivery['lead_id']}: verificação pendente: {detail}", seconds=300)
                                continue
                            if confirmed is False:
                                reconciling_only = False
                            store.finish(delivery['id'], 'added' if confirmed else 'retry', '' if confirmed else 'Reconciliação: lead não participa do grupo; vaga liberada com segurança para nova tentativa.')
                            store.event(cid, f"Grupo {group['slot']}: lead #{delivery['lead_id']} {'adicionado e confirmado pela reconciliação' if confirmed else 'não localizado no grupo; liberado para nova tentativa segura' }.")
                        if unresolved:
                            store.event_recent(cid, f"Grupo {group['slot']}: {unresolved} consultas ainda sem conclusão, incluindo {busy_checks} aguardando contas disponíveis. Contatos preservados; nenhum reenvio foi liberado por falta de resposta.", seconds=300)
                    if store.get(cid)['status'] != 'running':
                        break
                    # Re-read after reconciliation. Unknown outcomes never consume
                    # quota, but confirmed and in-flight sends still reserve slots.
                    current_groups = store.groups(cid)
                    used = next((g['today'] for g in current_groups if g['id'] == gid), 0) if settings['limit_scope'] == 'group' else sum(g['today'] for g in current_groups)
                    limit = group['daily_limit'] if settings['limit_scope'] == 'group' else settings['daily_limit']
                    if used >= limit:
                        continue
                operation_session = group.get('creator') or names[0]
                creation_requested = False
                try:
                    if group['channel_id'] and group['status'] != 'ready' and hasattr(gateway, 'member_count'):
                        await store.refresh_member_count(group, gateway)
                    if group['status'] == 'pending':
                        store.event(cid, f"Grupo {group['slot']}: iniciando criação ou vínculo do grupo no Telegram.")
                        store.group_update(gid, status='creating')
                        eligible = [name for name in names if not session_wait_until(data_dir, name)]
                        if not eligible:
                            store.group_update(gid, status='pending')
                            store.event_recent(cid, f"Grupo {group['slot']}: aguardando uma sessão autorizada para criar ou vincular; nenhuma queda foi confirmada.")
                            continue
                        owner = eligible[(group['slot'] - 1) % len(eligible)]
                        operation_session = owner
                        descriptions = settings.get('descriptions', [])
                        group_images = settings.get('group_images') or ([settings['group_image']] if settings.get('group_image') else [])
                        creation_requested = True
                        created = await gateway.create({**group,
                            'description': descriptions[(group['slot'] - 1) % len(descriptions)] if descriptions else '',
                            'group_image': group_images[(group['slot'] - 1) % len(group_images)] if group_images else ''}, owner, lambda **values: store.group_update(gid, **values))
                        store.group_update(gid, **created, status='warming' if settings['warming'] else 'ready',
                                           warm_until=time.time() + settings['warm_days'] * 86400 if settings['warming'] else 0)
                        admins = admin_usernames(settings.get('admin_usernames', settings.get('admin_username')))
                        for username in admins if not group['reference'] else []:
                            try:
                                await gateway.promote_admin({**group, **created}, username)
                                store.event(cid, f"Grupo {group['slot']}: @{username} definido como administrador.")
                            except Exception as error:
                                store.event(cid, f"Grupo {group['slot']}: não foi possível promover @{username}: {error}. Verifique o administrador no Telegram.")
                        store.event(cid, f"Grupo {group['slot']}: criado/vinculado com sucesso.")
                        if hasattr(gateway, 'member_count'):
                            await store.refresh_member_count({**group, **created}, gateway)
                        worked = True
                    elif group['status'] == 'warming':
                        if time.time() >= group['warm_until']:
                            store.group_update(gid, status='ready')
                        elif time.time() >= group['next_message']:
                            index = group['message_index']
                            store.group_update(gid, next_message=time.time() + settings['warm_interval'] * 60, message_index=index + 1)
                            store.event(cid, f"Grupo {group['slot']}: preparando envio de aquecimento.")
                            warm_sessions = [name for name in names if not session_wait_until(data_dir, name)]
                            if not warm_sessions:
                                continue
                            operation_session = warm_sessions[index % len(warm_sessions)]
                            messages = settings['messages']
                            images = settings.get('images', [])
                            content_index = index % (len(messages) + len(images))
                            if content_index < len(messages):
                                await gateway.warm(group, operation_session, messages[content_index])
                            else:
                                image = os.path.join(os.path.dirname(store.path), 'campaign_media', images[content_index - len(messages)])
                                await gateway.warm(group, operation_session, '', image=image)
                            warm_failures.pop(gid, None)
                            store.event(cid, f"Grupo {group['slot']}: conteúdo de aquecimento enviado.")
                            worked = True
                    elif group['status'] == 'ready':
                        if reconciling_only:
                            continue
                        waits = {item['name']: item for item in session_wait_details(data_dir, names)}
                        loaded = getattr(gateway, 'sessions', {name: True for name in names})
                        available_names = [name for name in names if name not in waits and name in loaded]
                        if not available_names:
                            blocked = [
                                f"{name}: indisponível até {waits[name]['until_text']} ({waits[name]['kind'] or waits[name]['reason']})"
                                if name in waits else f'{name}: não carregada ou inválida'
                                for name in names
                            ]
                            store.event_once(cid, 'Todas as sessões desta tarefa estão indisponíveis. Nenhum lead foi enviado. A tarefa continua ativa e testará novamente assim que a próxima espera vencer. ' + ' | '.join(blocked))
                            next_wait = min((waits[name]['until'] for name in waits if waits[name].get('until')), default=None)
                            await wait(max(1, min(60, next_wait - time.time())) if next_wait else 60)
                            continue
                        if hasattr(gateway, 'prepare_sources'):
                            store.event_recent(cid, 'Preparando as referências da origem. Contas disponíveis poderão continuar mesmo se a coleta inicial demorar.', seconds=60)
                            try:
                                await asyncio.wait_for(gateway.prepare_sources(store, cid, available_names), timeout=SOURCE_PREPARATION_TIMEOUT)
                            except TimeoutError:
                                store.event_recent(cid, 'A coleta inicial continuará do ponto salvo. Iniciando as contas disponíveis sem aguardar a coleta completa.', seconds=60)
                        expired = expired_session_waits(data_dir, names)
                        if expired:
                            store.event_recent(cid, 'Prazo de espera encerrado para: ' + ', '.join(expired) + '. As contas poderão ser consultadas novamente; o fim do prazo não confirma que o Telegram já liberou a conta.', seconds=300)
                        if settings.get('parallel_sessions', False):
                            group_work = bool(await parallel_group_additions(
                                store, cid, group, gateway, available_names, settings))
                            if group_work:
                                had_work = True
                                break
                            continue
                        delivery, waiting_reason = store.claim(cid, gid, diagnose=True,
                                                               blocked_sources=getattr(gateway, 'blocked_sources_for', lambda name: [])(None))
                        if not delivery:
                            store.group_wait_event(cid, group['slot'], waiting_reason)
                            continue
                        store.event(cid, f"Grupo {group['slot']}: iniciando tentativa para o lead #{delivery['lead_id']} da fila compartilhada.")
                        try:
                            added = None
                            restriction_errors = []
                            used_session = None
                            # Rotate immediately when one account is limited.
                            # Do not turn a valid group into an error/review
                            # item merely because one session was spam-limited.
                            starting_turn = turn
                            turn += 1
                            reference_exhausted = False
                            deferred_lookup = False
                            previous_reference_failures = store.reference_attempts(delivery['id'])
                            for offset in range(len(available_names)):
                                candidate = available_names[(starting_turn + offset) % len(available_names)]
                                if candidate in previous_reference_failures:
                                    continue
                                # Lightweight test/custom gateways may not
                                # expose the production ``sessions`` mapping.
                                if candidate not in loaded:
                                    continue
                                try:
                                    used_session = candidate
                                    operation_session = candidate
                                    lead_label = str(delivery['payload'].get('username') or delivery['payload'].get('id') or 'sem username')[:100]
                                    store.event(cid, f"Grupo {group['slot']}: sessão {candidate} iniciando adição do lead #{delivery['lead_id']} ({lead_label}).")
                                    added = await gateway.invite(group, candidate, delivery['payload'], store.reservation(delivery['id'], candidate))
                                    used_session = candidate
                                    break
                                except Exception as error:
                                    if session_auth_error(error) is not None:
                                        cause = session_auth_error(error)
                                        failed_name = auth_session_name(error, candidate)
                                        place_session_on_wait(data_dir, failed_name, cause)
                                        store.event(cid, f'Sessão {failed_name}: falha de autorização ({type(cause).__name__}); reconecte a conta. Grupo preservado; as outras sessões continuarão.')
                                        used_session = None
                                        continue
                                    if frozen_account(error):
                                        mark_session_frozen(data_dir, candidate)
                                        store.event(cid, f'Sessão {candidate}: conta congelada pelo Telegram, suspensa até revisão no aplicativo oficial.')
                                        if isinstance(error, InviteConfirmationError):
                                            raise
                                        used_session = None
                                        continue
                                    if isinstance(error, (SourceLookupPendingError, SourceReferenceInvalidError)):
                                        used_session = None
                                        deferred_lookup = True
                                        store.defer_reference(delivery['id'], error, max(30, getattr(error, 'retry_after', 300)))
                                        store.event_recent(cid, f"Grupo {group['slot']}: sessão {candidate}: {error} Contato adiado; seguindo para outros contatos.", seconds=60)
                                        break
                                    if isinstance(error, LeadReferenceInvalidError) or type(error).__name__ == 'UserIdInvalidError':
                                        used_session = None
                                        reference_exhausted = store.reference_failed(delivery['id'], candidate, names, error)
                                        if reference_exhausted:
                                            break
                                        continue
                                    if not session_restriction(error):
                                        raise
                                    used_session = None
                                    until = place_session_on_wait(data_dir, candidate, error)
                                    restriction_errors.append((candidate, error, until))
                                    store.event(
                                        cid,
                                        f"Sessão {candidate} entrou em espera até {brasilia_time(until)} BRT: limite temporário do Telegram ({type(error).__name__}). A tarefa seguirá com as outras sessões."
                                    )
                            if used_session is None:
                                if reference_exhausted or deferred_lookup:
                                    continue
                                details = '; '.join(f'{name}: {type(error).__name__}' for name, error, _ in restriction_errors)
                                store.finish(delivery['id'], 'retry', f'Sessões em espera: {details}'[:1000])
                                store.event(cid, f"Grupo {group['slot']}: lead #{delivery['lead_id']} aguardará uma sessão disponível; o grupo permanece ativo. {details}")
                                continue
                            status = 'skipped' if added is None else ('added' if added else 'failed')
                            store.finish(delivery['id'], status, 'Identidade já utilizada' if added is None else ('' if added else 'Telegram não permitiu adicionar este lead'))
                            store.event(cid, f"Grupo {group['slot']}: lead #{delivery['lead_id']} {'adicionado' if added else ('ignorado por duplicidade' if added is None else 'não adicionado pelo Telegram')} ({used_session}).")
                        except Exception as error:
                            if isinstance(error, GroupAccessError) or expired_group_invite(error):
                                store.finish(delivery['id'], 'retry', str(error))
                                raise
                            # Privacy and invalid-user errors are definite failures. Others may
                            # have occurred after Telegram accepted the request: do not retry.
                            definite = type(error).__name__ in {'LeadResolutionError', 'LeadReferenceInvalidError', 'SourceReferenceInvalidError', 'UserPrivacyRestrictedError', 'UserNotMutualContactError', 'InputUserDeactivatedError', 'UserIdInvalidError', 'UserNotParticipantError', 'UsernameNotOccupiedError', 'UsernameInvalidError', 'UserChannelsTooMuchError', 'UserKickedError', 'UserBannedInChannelError', 'UserBotError'}
                            store.finish(delivery['id'], 'failed' if definite else 'unknown', str(error), error_kind=type(error).__name__)
                            store.event(cid, f"Grupo {group['slot']}: sessão {used_session or 'não selecionada'} · lead #{delivery['lead_id']} {'não adicionado' if definite else 'não confirmado'}: {error}")
                            if not definite and not isinstance(error, InviteConfirmationError):
                                raise
                        worked = True
                except Exception as error:
                    kind = type(error).__name__
                    if sqlite_lock_error(error) or isinstance(error, CampaignSessionDatabaseBusy):
                        saved = next(g for g in store.groups(cid) if g['id'] == gid)
                        if saved['channel_id'] or saved['reference'] or not creation_requested or isinstance(error, CampaignSessionDatabaseBusy):
                            status = ('warming' if saved['warm_until'] > time.time() else 'ready') if saved['channel_id'] else 'pending'
                            store.group_update(gid, status=status, error='')
                            store.event_recent(cid, f"Grupo {group['slot']}: banco SQLite temporariamente ocupado. Nova tentativa automática em 15 segundos.", seconds=60)
                            await wait(15)
                            continue
                    if transient_request(error) and group['status'] == 'warming':
                        warm_failures[gid] = warm_failures.get(gid, 0) + 1
                        store.event(cid, f"Grupo {group['slot']}: comunicação temporariamente indisponível; o próximo envio será tentado automaticamente. Detalhe: {error}")
                        continue
                    if transient_request(error) and group['status'] in {'ready', 'warming'}:
                        store.event(cid, f"Grupo {group['slot']}: falha temporária de comunicação; a tarefa continuará e tentará novamente automaticamente. Detalhe: {kind}: {error}")
                        continue
                    if session_auth_error(error) is not None:
                        cause = session_auth_error(error)
                        failed_name = auth_session_name(error, operation_session)
                        place_session_on_wait(data_dir, failed_name, cause)
                        # Read the persisted identity: creation may have succeeded before
                        # a subsequent account request failed. Never create a duplicate.
                        saved = next(g for g in store.groups(cid) if g['id'] == gid)
                        status = ('warming' if saved['warm_until'] > time.time() else 'ready') if saved['channel_id'] else 'pending'
                        store.group_update(gid, status=status, error='')
                        store.event(cid, f'Sessão {failed_name}: falha de autorização ({type(cause).__name__}). Reconecte a conta e evite usar a mesma sessão em servidores diferentes. Grupo {group["slot"]} preservado; não há evidência de queda. Sessão suspensa até reconexão e validação bem-sucedida.')
                        worked = True
                        continue
                    if session_restriction(error) or frozen_account(error):
                        if frozen_account(error):
                            mark_session_frozen(data_dir, operation_session)
                        else:
                            place_session_on_wait(data_dir, operation_session, error)
                        saved = next(g for g in store.groups(cid) if g['id'] == gid)
                        status = ('warming' if saved['warm_until'] > time.time() else 'ready') if saved['channel_id'] else 'pending'
                        store.group_update(gid, status=status, error='')
                        store.event(cid, f'Sessão {operation_session}: restrição da conta ({kind}); grupo preservado. Nenhuma queda foi confirmada.')
                        worked = True
                        continue
                    if isinstance(error, GroupAccessError) or expired_group_invite(error) or kind in {'ChannelPrivateError', 'ChatAdminRequiredError', 'ChatWriteForbiddenError', 'UserBannedInChannelError'}:
                        message = f'[ACESSO] {kind}: {error}. Falha de acesso ou permissão; não confirma exclusão ou banimento do grupo.'
                    else:
                        message = f'[OPERACAO] {kind}: {error}. A operação precisa de revisão; a queda do grupo não foi confirmada.'
                    report_exception('campaign.group_exception', error, task_id=cid, group_slot=group['slot'])
                    store.group_update(gid, status='error', error=message[:1000])
                    store.event(cid, f"Grupo {group['slot']}: {message} As outras tarefas e grupos disponíveis continuam.")
                    worked = True
                if worked:
                    had_work = True
                    delay = random.randint(settings.get('delay_min', settings.get('delay', 60)), settings.get('delay_max', settings.get('delay', 60)))
                    store.event(cid, f"Grupo {group['slot']}: intervalo de {delay}s antes da próxima tentativa.")
                    await wait(delay)
                    worked = False
                    # Complete the current group's daily goal before moving to
                    # the next slot.  A later group starts only when this one
                    # has no eligible lead or has reached its own limit.
                    break
            if not had_work:
                if store.current_base_exhausted(cid, names):
                    total = store.lead_count(cid)
                    message = (f'Base atual esgotada: os {total} contato(s) selecionado(s) já possuem '
                               'resultado terminal em todos os grupos processáveis. A tarefa foi pausada '
                               'automaticamente; importe novos contatos ou substitua a lista para continuar.')
                    store.state(cid, 'paused', message)
                    store.event_once(cid, message)
                    break
                await wait(15)
            else:
                await asyncio.sleep(0)
    except Exception as error:
        # A campaign must only stop on an explicit user pause. The worker
        # below recreates the gateway and resumes this loop after this log.
        report_exception('campaign.executor_exception', error, task_id=cid)
        store.event(cid, f'Erro inesperado no executor: {error}. A tarefa permanece ativa.')
    finally:
        await gateway.close()


class CampaignSupervisor:
    """Restore persisted work independently of HTTP requests and browser sessions.

    One supervisor belongs to the application's single server process. Stopping
    it leaves persisted running intent intact for the next server startup.
    """

    def __init__(self, restore, interval=30):
        self.restore = restore
        self.interval = interval
        self._stop = threading.Event()
        self._guard = threading.Lock()
        self._thread = None

    def scan(self):
        try:
            self.restore()
        except Exception as error:
            report_exception('campaign.supervisor_exception', error)

    def start(self):
        with self._guard:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self.scan()
            self._thread = threading.Thread(target=self._run, name='group-campaign-supervisor', daemon=True)
            self._thread.start()

    def _run(self):
        while not self._stop.wait(self.interval):
            self.scan()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)


def register_campaign_routes(app, login_required, get_paths, get_sessions, get_api, check_lock, set_lock, get_locks,
                             list_usernames=None, get_background_api=None):
    from flask import g, request, jsonify, session
    workers = {}
    stores = {}
    known_users = set()
    guard = threading.RLock()
    group_actions_busy = set()
    admin_repair_jobs = {}
    runtimes = {}
    worker_sessions = {}
    connection_pools = {}

    def worker_busy(username, cid=None):
        return username in group_actions_busy or any(
            key[0] == username and (cid is None or key[1] == cid) and worker.is_alive()
            for key, worker in workers.items())

    def refresh_worker_lock(username):
        names = set().union(*(names for key, names in worker_sessions.items() if key[0] == username))
        get_locks(username)['group_campaign_sessions'] = names
        set_lock('group_campaign', any(key[0] == username for key in worker_sessions), username=username)


    def store_for(username):
        with guard:
            directory = get_paths(username)['data_dir']
            store = stores.get(directory)
            if store is None or not os.path.isfile(store.path):
                store = CampaignStore(directory)
                store.recover()
                stores[directory] = store
            known_users.add(username)
        return store

    def start_worker(username, cid, resuming=False):
        from telegram_runtime import require_supported_telethon
        require_supported_telethon()
        store = store_for(username)
        task = store.get(cid)
        with guard:
            if resuming and store.get(cid)['status'] != 'running':
                return
            key = (username, cid)
            if worker_busy(username, cid):
                raise ValueError('Esta tarefa de grupos já está em execução ou encerrando')
            allowed, message = check_lock('group_campaign_start', username=username)
            if not allowed or get_locks(username).get('extraction'):
                raise ValueError(message if not allowed else 'Aguarde a extração terminar')
            api = get_background_api(username) if resuming and get_background_api else get_api()
            if not all(api):
                raise ValueError('Configure sua API primeiro')
            manager = get_sessions(username)
            saved = {row['session_name']: row for row in manager.load_sessions(force_reload=True)}
            names = task['settings']['sessions']
            usable = {}
            for name in names:
                info = saved.get(name)
                status = str((info or {}).get('status') or 'active').lower()
                # ``flood`` is a temporary account wait, not an invalid
                # session. Keep it in the pool so the task can start and
                # resume on its own when the cooldown expires.
                if not info or not info.get('active', True) or status in {'invalid', 'corrupted', 'disconnected', 'banned'}:
                    store.event(cid, f'Sessão {name} indisponível e ignorada ao iniciar; as demais sessões continuarão a tarefa.')
                    continue
                usable[name] = info
                if manager.is_session_flooded(name):
                    store.event(cid, session_start_wait_message(name))
            if not usable:
                raise ValueError('Nenhuma sessão válida disponível para iniciar a tarefa')
            paths = get_paths(username)
            session_data = usable
            pool = connection_pools.setdefault(username, None)
            if pool is None:
                pool = connection_pools[username] = CampaignConnectionPool()
            if not resuming:
                store.prepare_start(cid)
            gateway = pool.attach(TelegramCampaignGateway(paths, session_data, api))
            if resuming:
                store.event(cid, 'Execução retomada automaticamente no servidor. Não é necessário manter o navegador ou o computador ligado.')
            store.event(cid, f'Tarefa iniciada com {len(usable)} sessão(ões) válida(s). O executor está ativo; acompanhe abaixo a próxima ação ou o motivo da espera.')
            worker_sessions[key] = set(usable)
            refresh_worker_lock(username)

            def run():
                async def with_runtime():
                    current_gateway = gateway
                    while store.get(cid)['status'] == 'running':
                        with guard:
                            runtimes[key] = (cid, current_gateway, asyncio.get_running_loop())
                        try:
                            await campaign_loop(store, cid, current_gateway)
                        finally:
                            with guard:
                                runtimes.pop(key, None)
                        if store.get(cid)['status'] == 'running':
                            store.event(cid, 'Executor reiniciado automaticamente após um erro.')
                            await asyncio.sleep(5)
                            current_gateway = pool.attach(TelegramCampaignGateway(paths, session_data, api))
                try:
                    asyncio.run(with_runtime())
                except Exception as error:
                    store.event(cid, f'Erro ao reiniciar o executor: {error}. A tarefa continua marcada como ativa.')
                finally:
                    try:
                        with store.db() as conn:
                            conn.execute("""UPDATE deliveries
                                            SET status='unknown', error='Executor encerrado durante a pausa. Resultado pendente de confirmação.'
                                            WHERE campaign_id=? AND status='sending'
                                              AND EXISTS (SELECT 1 FROM campaigns WHERE id=? AND status='paused')""",
                                         (cid, cid))
                    finally:
                        with guard:
                            worker_sessions.pop(key, None)
                            refresh_worker_lock(username)

            worker = threading.Thread(target=run, daemon=True)
            workers[key] = worker
            try:
                worker.start()
            except Exception:
                if not resuming:
                    store.state(cid, 'paused', 'Não foi possível iniciar o processo')
                worker_sessions.pop(key, None)
                workers.pop(key, None)
                refresh_worker_lock(username)
                asyncio.run_coroutine_threadsafe(pool.execute(gateway._gateway, 'close', (), {}), pool.loop)
                raise

    def restore_saved_campaigns():
        usernames = set(list_usernames()) if list_usernames else set()
        with guard:
            usernames.update(known_users)
        for username in sorted(usernames):
            try:
                with guard:
                    if username in group_actions_busy:
                        continue
                    paths = get_paths(username)
                    if not paths or not os.path.isfile(os.path.join(paths['data_dir'], 'group_campaigns.db')):
                        continue
                    store = store_for(username)
                    with store.db() as conn:
                        pending = [row[0] for row in conn.execute("SELECT id FROM campaigns WHERE status='running' ORDER BY id")]
                    if not pending:
                        continue
                    for cid in pending:
                        if worker_busy(username, cid):
                            continue
                        try:
                            start_worker(username, cid, resuming=True)
                        except Exception as error:
                            store.event_recent(cid, f'Retomada automática aguardando: {error}. Nova verificação em 30 segundos.', seconds=300)
            except Exception as error:
                report_exception('campaign.restore_exception', error)

    def endpoint(function):
        from functools import wraps
        @wraps(function)
        def wrapped(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except (ValueError, KeyError, TypeError, UnicodeError) as error:
                return jsonify(success=False, error=str(error)), 400
        return login_required(wrapped)

    def activity_batch(store, cursor, task_id=None):
        with store.db() as conn:
            scope = ' AND e.campaign_id=?' if task_id is not None else ''
            params = (cursor, task_id) if task_id is not None else (cursor,)
            rows = store.present_events(conn, conn.execute(
                'SELECT e.id,e.campaign_id,e.message,e.created,COALESCE(c.through_id,0) AS logs_cleared_through '
                'FROM events e LEFT JOIN log_clears c ON c.campaign_id=e.campaign_id '
                'WHERE e.id>?' + scope + ' ORDER BY e.id LIMIT 500', params))
            latest = {row['campaign_id']: row for row in rows}
            for campaign, row in latest.items():
                row['task_counts'] = store._delivery_counts(conn, campaign)
                row['lead_progress'] = store._lead_progress(conn, campaign)
            return rows

    @app.route('/api/group-campaigns/<int:cid>/events')
    @endpoint
    def campaign_activity_api(cid):
        store = store_for(session['username'])
        cursor = max(0, request.args.get('after', 0, type=int))
        return jsonify(success=True, events=activity_batch(store, cursor, cid))

    @app.route('/api/group-campaigns/events/stream')
    @endpoint
    def campaign_event_stream():
        from flask import Response
        store = store_for(session['username'])
        trace_id = getattr(g, 'diagnostic_id', None)
        task_id = request.args.get('task', type=int)
        after = request.headers.get('Last-Event-ID') or request.args.get('after')
        if after is None and request.args.get('tail') == '1':
            with store.db() as conn:
                after = conn.execute('SELECT COALESCE(MAX(id), 0) FROM events').fetchone()[0]
        cursor = max(0, int(after or 0))

        def stream_rows():
            nonlocal cursor
            while True:
                rows = activity_batch(store, cursor, task_id)
                if rows:
                    cursor = rows[-1]['id']
                    yield f'id: {cursor}\ndata: {json.dumps(rows, ensure_ascii=False)}\n\n'
                else:
                    yield 'event: heartbeat\ndata: {}\n\n'
                time.sleep(3)

        def generate():
            try:
                yield from stream_rows()
            except Exception as error:
                report_exception('campaign.activity_stream_exception', error, trace_id=trace_id)

        return Response(generate(), mimetype='text/event-stream', headers={
            'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'})

    @app.route('/api/group-campaigns/<int:cid>/logs/clear', methods=['POST'])
    @endpoint
    def campaign_clear_logs(cid):
        return jsonify(success=True, logs_cleared_through=store_for(session['username']).clear_events(cid))

    def campaign_save_payload():
        if request.mimetype == 'multipart/form-data':
            payload = json.loads(request.form.get('payload', '{}'))
        else:
            payload = request.get_json() or {}
        if not isinstance(payload, dict):
            raise ValueError('Dados da tarefa inválidos')
        upload = request.files.get('file')
        lead_upload = None
        if upload and upload.filename:
            lead_upload = (upload.filename, upload.stream.read(25 * 1024 * 1024 + 1))
        elif payload.get('lead_file_selected') or request.mimetype == 'multipart/form-data':
            raise ValueError('O arquivo de leads não chegou ao servidor. Selecione o arquivo novamente e salve a tarefa.')
        return payload, lead_upload

    @app.route('/api/group-campaigns/session-options', methods=['GET'])
    @endpoint
    def campaign_session_options():
        username = session['username']
        store = store_for(username)
        with store.db() as conn:
            reservations = [
                {'id': row['id'], 'sessions': json.loads(row['settings']).get('sessions', [])}
                for row in conn.execute("SELECT id, settings FROM campaigns WHERE status='running'")
            ]
        fields = ('session_name', 'first_name', 'last_name', 'name', 'username', 'phone', 'active', 'status')
        sessions = [
            {field: account[field] for field in fields if field in account}
            for account in get_sessions(username).load_sessions(force_reload=True)
        ]
        return jsonify(success=True, sessions=sessions, reservations=reservations)

    @app.route('/api/group-campaigns/summary', methods=['GET'])
    @endpoint
    def campaign_dashboard_summary():
        username = session['username']
        result = store_for(username).dashboard_summary()
        with guard:
            result['worker_active'] = worker_busy(username)
        return jsonify(success=True, **result)

    @app.route('/api/group-campaigns', methods=['GET', 'POST'])
    @endpoint
    def campaigns_api():
        username = session['username']
        with observe_phase('campaign.store'):
            store = store_for(username)
        if request.method == 'GET':
            if request.args.get('view') == 'compact':
                with observe_phase('campaign.task_list'):
                    result = store.task_list()
                task_id = request.args.get('task', type=int)
                if task_id is not None:
                    with observe_phase('campaign.task_detail'):
                        detail = store.snapshot(task_id)['campaigns']
                    if detail:
                        result['campaigns'] = [detail[0] if task['id'] == task_id else task for task in result['campaigns']]
            else:
                with observe_phase('campaign.full_snapshot'):
                    result = store.snapshot()
            with observe_phase('campaign.worker_state'):
                with guard:
                    result['worker_active'] = worker_busy(username)
                    result['active_worker_ids'] = [key[1] for key, worker in workers.items() if key[0] == username and worker.is_alive()]
            return jsonify(success=True, **result)
        payload, lead_upload = campaign_save_payload()
        sessions = get_sessions(username).load_sessions()
        names = payload.get('sessions', [])
        if not isinstance(names, list) or not names or any(name not in {s['session_name'] for s in sessions if s.get('active', True) and s.get('status', 'active') == 'active'} for name in names):
            raise ValueError('Selecione sessões ativas disponíveis')
        cid = store.create(payload, names, lead_upload=lead_upload)
        return jsonify(success=True, id=cid, lead_count=store.lead_count(cid))

    @app.route('/api/group-campaigns/<int:cid>', methods=['PUT', 'DELETE'])
    @endpoint
    def campaign_edit_api(cid):
        username = session['username']
        with guard:
            if worker_busy(username, cid):
                raise ValueError('Pause e aguarde a operação atual terminar antes de editar ou excluir tarefas')
            store = store_for(username)
            if request.method == 'DELETE':
                store.delete(cid)
            else:
                payload, lead_upload = campaign_save_payload()
                settings = store.get(cid)['settings']
                payload.setdefault('images', settings.get('images', []))
                payload.setdefault('group_image', settings.get('group_image', ''))
                if 'group_images' not in payload and not payload.get('group_image'):
                    payload['group_images'] = settings.get('group_images', [settings['group_image']] if settings.get('group_image') else [])
                payload.setdefault('descriptions', settings.get('descriptions', []))
                names = payload.get('sessions', [])
                available = {s['session_name'] for s in get_sessions(username).load_sessions() if s.get('active', True) and s.get('status', 'active') == 'active'}
                if not isinstance(names, list) or not names or any(name not in available for name in names):
                    raise ValueError('Selecione sessões ativas disponíveis')
                store.edit(cid, payload, names, lead_upload=lead_upload)
                return jsonify(success=True, id=cid, lead_count=store.lead_count(cid))
        return jsonify(success=True, id=cid)

    @app.route('/api/group-campaigns/images', methods=['POST'])
    @endpoint
    def campaign_images_api():
        import uuid
        files = request.files.getlist('images')
        if not files or len(files) > 30:
            raise ValueError('Selecione entre 1 e 30 imagens')
        validated = []
        total = 0
        for file in files:
            data = file.read(10 * 1024 * 1024 + 1)
            total += len(data)
            if len(data) > 10 * 1024 * 1024 or total > 30 * 1024 * 1024:
                raise ValueError('Limite de 10 MB por imagem e 30 MB por seleção')
            extension = ('jpg' if data.startswith(b'\xff\xd8\xff') else
                         'png' if data.startswith(b'\x89PNG\r\n\x1a\n') else
                         'webp' if data.startswith(b'RIFF') and data[8:12] == b'WEBP' else None)
            if not extension:
                raise ValueError('Use imagens JPG, PNG ou WebP')
            validated.append((uuid.uuid4().hex + '.' + extension, data))
        directory = os.path.join(get_paths(session['username'])['data_dir'], 'campaign_media')
        os.makedirs(directory, exist_ok=True)
        for name, data in validated:
            with open(os.path.join(directory, name), 'wb') as output:
                output.write(data)
        return jsonify(success=True, images=[name for name, _ in validated])

    @app.route('/api/group-campaigns/<int:cid>/leads/export', methods=['GET'])
    @endpoint
    def campaign_export_leads_api(cid):
        from flask import send_file
        store = store_for(session['username'])
        members = store.export_leads(cid)
        content = io.BytesIO(json.dumps({'members': members}, ensure_ascii=False, indent=2).encode('utf-8'))
        response = send_file(content, mimetype='application/json', as_attachment=True,
                             download_name=f'leads-tarefa-{cid}.json', max_age=0)
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @app.route('/api/group-campaigns/leads', methods=['POST'])
    @endpoint
    def campaign_leads_api():
        file = request.files.get('file')
        if not file or not file.filename:
            raise ValueError('Selecione um arquivo de leads')
        cid = integer(request.form.get('campaign_id'), 'Selecione a tarefa', high=2147483647)
        stats = store_for(session['username']).import_leads(file.filename, file.stream.read(25 * 1024 * 1024 + 1), cid=cid, mode=request.form.get('mode', 'replace'))
        return jsonify(success=True, **stats)

    @app.route('/api/group-campaigns/<int:cid>/groups/<int:gid>', methods=['PUT'])
    @endpoint
    def campaign_group_api(cid, gid):
        username = session['username']
        with guard:
            store = store_for(username)
            if store.get(cid)['status'] == 'running':
                raise ValueError('Pause esta tarefa antes de editar ou substituir seus grupos')
            if username in group_actions_busy:
                raise ValueError('Aguarde a operação manual de grupos terminar antes de substituir o grupo')
            if worker_busy(username, cid):
                raise ValueError('Esta tarefa já está pausada. Aguarde a operação em andamento terminar; a substituição será liberada automaticamente')
            store.edit_group(cid, gid, request.get_json() or {})
        return jsonify(success=True)

    @app.route('/api/group-campaigns/<int:cid>/groups/<int:gid>', methods=['DELETE'])
    @endpoint
    def campaign_delete_group_api(cid, gid):
        username = session['username']
        payload = request.get_json(silent=True) or {}
        with guard:
            if worker_busy(username):
                raise ValueError('Pause e aguarde a operação atual terminar antes de excluir o grupo.')
            store = store_for(username)
            if store.get(cid)['status'] == 'running':
                raise ValueError('Pause a tarefa antes de excluir o grupo.')
            group = next((item for item in store.groups(cid) if item['id'] == gid), None)
            if not group or not all(group.get(key) for key in ('channel_id', 'access_hash', 'creator')):
                raise ValueError('Grupo criado/vinculado não encontrado nesta tarefa.')
            if payload.get('confirmed') is not True or payload.get('title') != group['title'] or payload.get('channel_id') != group['channel_id']:
                raise ValueError('Confirme a exclusão permanente do grupo selecionado no painel e no Telegram.')
            if group['ownership'] and group['ownership']['status'] in {'pending', 'unknown'}:
                raise ValueError('Consulte o resultado da transferência de posse antes de excluir o grupo.')
            allowed, message = check_lock('group_factory', username=username)
            if not allowed or get_locks(username).get('extraction'):
                raise ValueError(message if not allowed else 'Aguarde a extração terminar.')
            manager = get_sessions(username)
            saved = {row['session_name']: row for row in manager.load_sessions(force_reload=True)}
            creator = group['creator']
            info = saved.get(creator)
            if not info or not info.get('active', True) or info.get('status', 'active') != 'active' or manager.is_session_flooded(creator):
                raise ValueError('A sessão criadora está indisponível.')
            api = get_api()
            if not all(api):
                raise ValueError('Configure sua API primeiro.')
            gateway = TelegramCampaignGateway(get_paths(username), {creator: info}, api)
            set_lock('group_campaign', True, username=username)
            group_actions_busy.add(username)

        sent = False

        def before_send():
            nonlocal sent
            store.begin_group_deletion(cid, gid)
            sent = True

        async def run():
            try:
                await asyncio.wait_for(gateway.delete_group(group, before_send), timeout=60)
            finally:
                try:
                    await asyncio.wait_for(gateway.close(), timeout=10)
                except Exception:
                    pass

        try:
            asyncio.run(run())
            store.finish_group_deletion(cid, gid, 'confirmed')
            return jsonify(success=True, message='Grupo excluído do Telegram e removido do painel. Histórico de leads preservado.')
        except Exception as error:
            if sent:
                from telethon.errors import RPCError
                definite = isinstance(error, RPCError) and getattr(error, 'code', 500) in {400, 401, 403, 404, 406, 420}
                store.finish_group_deletion(cid, gid, 'failed' if definite else 'unknown')
            messages = {
                'ChatAdminRequiredError': 'Somente o dono atual pode excluir este grupo.',
                'ChannelTooLargeError': 'O Telegram não permite excluir este grupo devido ao tamanho dele.',
                'ChannelPrivateError': 'A sessão não tem acesso ao grupo. Isso não confirma que ele foi excluído.',
                'ChannelInvalidError': 'O Telegram não reconheceu o grupo. A exclusão não foi confirmada.',
            }
            message = str(error) if isinstance(error, OwnershipValidationError) else messages.get(type(error).__name__, 'Exclusão não confirmada. O grupo foi mantido no painel; confira o Telegram antes de tentar novamente.')
            store.event(cid, f"Grupo {group['slot']}: {message}")
            return jsonify(success=False, error=message), 400
        finally:
            with guard:
                group_actions_busy.discard(username)
                set_lock('group_campaign', False, username=username)

    @app.route('/api/group-campaigns/<int:cid>/groups/<int:gid>/members', methods=['POST'])
    @endpoint
    def campaign_members_api(cid, gid):
        username = session['username']
        standalone = False
        with guard:
            store = store_for(username)
            store.get(cid)
            group = next((item for item in store.groups(cid) if item['id'] == gid), None)
            if not group or not all(group.get(key) for key in ('channel_id', 'access_hash', 'creator')):
                raise ValueError('O grupo ainda não foi criado ou vinculado.')
            if group['deletion_status'] in {'pending', 'unknown'}:
                raise ValueError('Resolva a exclusão pendente antes de consultar membros.')
            runtime = runtimes.get((username, cid))
            if username in group_actions_busy:
                raise ValueError('Aguarde a operação atual terminar e atualize novamente.')
            if runtime:
                runtime_cid, gateway, loop = runtime
                if runtime_cid != cid or group['creator'] not in gateway.sessions:
                    raise ValueError('A sessão deste grupo está indisponível enquanto outra tarefa executa.')
                future = asyncio.run_coroutine_threadsafe(store.refresh_member_count(group, gateway), loop)
            else:
                if worker_busy(username):
                    raise ValueError('Aguarde a tarefa iniciar ou encerrar e atualize novamente.')
                allowed, message = check_lock('group_factory', username=username)
                if not allowed or get_locks(username).get('extraction'):
                    raise ValueError(message if not allowed else 'Aguarde a extração terminar.')
                manager = get_sessions(username)
                saved = {item['session_name']: item for item in manager.load_sessions(force_reload=True)}
                info = saved.get(group['creator'])
                if not info or not info.get('active', True) or info.get('status', 'active') != 'active' or manager.is_session_flooded(group['creator']):
                    raise ValueError('A sessão criadora está indisponível.')
                api = get_api()
                if not all(api):
                    raise ValueError('Configure sua API primeiro.')
                gateway = TelegramCampaignGateway(get_paths(username), {group['creator']: info}, api)
                set_lock('group_campaign', True, username=username)
                group_actions_busy.add(username)
                standalone = True

        async def read():
            try:
                await store.refresh_member_count(group, gateway)
            finally:
                try:
                    await asyncio.wait_for(gateway.close(), timeout=5)
                except Exception:
                    pass

        try:
            if standalone:
                asyncio.run(read())
            else:
                future.result(timeout=25)
            current = next(item for item in store.groups(cid) if item['id'] == gid)
            return jsonify(success=True, members=current['members'])
        except Exception:
            if not standalone:
                future.cancel()
            return jsonify(success=False, error='Não foi possível atualizar a contagem agora. Tente novamente.'), 400
        finally:
            if standalone:
                with guard:
                    group_actions_busy.discard(username)
                    set_lock('group_campaign', False, username=username)

    @app.route('/api/group-campaigns/<int:cid>/groups/<int:gid>/remove-deleted-members', methods=['POST'])
    @endpoint
    def campaign_remove_deleted_members_api(cid, gid):
        username = session['username']
        with guard:
            store = store_for(username)
            task = store.get(cid)
            if task['status'] == 'running' or worker_busy(username):
                raise ValueError('Pause e aguarde a tarefa terminar antes de remover contas excluídas.')
            if username in group_actions_busy:
                raise ValueError('Aguarde a operação atual deste grupo terminar.')
            group = next((item for item in store.groups(cid) if item['id'] == gid), None)
            if not group or not all(group.get(key) for key in ('channel_id', 'access_hash', 'creator')):
                raise ValueError('O grupo ainda não foi criado ou vinculado.')
            if group['deletion_status'] in {'pending', 'unknown'}:
                raise ValueError('Resolva a exclusão pendente antes de remover contas.')
            allowed, message = check_lock('group_factory', username=username)
            if not allowed or get_locks(username).get('extraction'):
                raise ValueError(message if not allowed else 'Aguarde a extração terminar.')

            manager = get_sessions(username)
            saved = {item['session_name']: item for item in manager.load_sessions(force_reload=True)}
            names = list(dict.fromkeys([group['creator'], *(task['settings'].get('sessions') or [])]))
            usable = {
                name: saved[name] for name in names
                if name in saved and saved[name].get('active', True)
                and saved[name].get('status', 'active') == 'active'
                and not manager.is_session_flooded(name)
            }
            if not usable:
                raise ValueError('Nenhuma sessão ativa da tarefa está disponível para a limpeza.')
            api = get_api()
            if not all(api):
                raise ValueError('Configure sua API primeiro.')
            gateway = TelegramCampaignGateway(get_paths(username), usable, api)
            set_lock('group_campaign', True, username=username)
            group_actions_busy.add(username)

        async def run():
            try:
                return await asyncio.wait_for(gateway.remove_deleted_members(group), timeout=300)
            finally:
                try:
                    await asyncio.wait_for(gateway.close(), timeout=10)
                except Exception:
                    pass

        try:
            result = asyncio.run(run())
            message = (
                f"Limpeza concluída com a sessão {result['session']}: "
                f"{result['removed']} de {result['found']} conta(s) excluída(s) removida(s)."
            )
            store.event(cid, f"Grupo {group['slot']}: {message}")
            return jsonify(success=True, message=message)
        except Exception as error:
            message = str(error) or 'Não foi possível remover as contas excluídas.'
            store.event(cid, f"Grupo {group['slot']}: falha ao remover contas excluídas: {message}")
            return jsonify(success=False, error=message), 400
        finally:
            with guard:
                group_actions_busy.discard(username)
                set_lock('group_campaign', False, username=username)

    @app.route('/api/group-campaigns/<int:cid>/groups/<int:gid>/repair-admins', methods=['POST'])
    @endpoint
    def campaign_repair_admins_api(cid, gid):
        username = session['username']
        with guard:
            store = store_for(username)
            task = store.get(cid)
            if task['status'] == 'running' or worker_busy(username, cid):
                return jsonify(success=False, code='admin_repair_busy',
                               error='Pause esta tarefa e aguarde o executor dela parar antes de dar admin total.'), 409
            if username in group_actions_busy:
                raise ValueError('Aguarde a operação atual deste grupo terminar.')
            group = next((item for item in store.groups(cid) if item['id'] == gid), None)
            if not group or not all(group.get(key) for key in ('channel_id', 'access_hash', 'creator')):
                raise ValueError('O grupo ainda não foi criado ou vinculado.')
            if group['deletion_status'] in {'pending', 'unknown'}:
                raise ValueError('Resolva a exclusão pendente antes de reparar os administradores.')
            creator = group['creator']
            locks = get_locks(username)
            conflicts = (
                ('group_visibility', 'Aguarde a verificação de grupos terminar.'),
                ('warming', 'Aguarde o aquecimento terminar.'),
                ('addition', 'Aguarde a adição de membros terminar.'),
                ('group_factory', 'Aguarde a criação de grupos terminar.'),
            )
            for lock_name, message in conflicts:
                if locks.get(lock_name):
                    raise ValueError(message)
            if locks.get('active_tasks'):
                raise ValueError('Aguarde as tarefas de adição terminarem.')
            manager = get_sessions(username)
            info = next((row for row in manager.load_sessions(force_reload=True)
                         if row['session_name'] == creator), None)
            if not creator_session_available(info):
                raise ValueError('A sessão criadora está indisponível.')
            api = get_api()
            if not all(api):
                raise ValueError('Configure sua API primeiro.')
            pool = connection_pools.get(username)
            if pool is None:
                pool = connection_pools[username] = CampaignConnectionPool()
            gateway = pool.attach(TelegramCampaignGateway(get_paths(username), {creator: info}, api))
            set_lock('group_campaign', True, username=username)
            group_actions_busy.add(username)

        async def run():
            try:
                return await gateway.repair_admins(group)
            finally:
                await gateway.close()

        try:
            result = asyncio.run(run())
            message = f"{result['updated']} administrador(es) atualizado(s)"
            if result.get('unchanged'):
                message += f" e {result['unchanged']} já estava(m) com admin total"
            message += '.'
            if result['errors']:
                message += ' Falhas: ' + '; '.join(result['errors'])
            store.event(cid, f"Grupo {group['slot']}: {message}")
            if result['errors']:
                return jsonify(success=False, error=message, **result), 400
            return jsonify(success=True, message=message, **result)
        except Exception as error:
            return jsonify(success=False, error=str(error)), 400
        finally:
            with guard:
                group_actions_busy.discard(username)
                refresh_worker_lock(username)

    @app.route('/api/group-campaigns/<int:cid>/repair-admins', methods=['POST', 'GET'])
    @endpoint
    def campaign_repair_all_admins_api(cid):
        username = session['username']
        key = (username, cid)
        if request.method == 'GET':
            with guard:
                job = admin_repair_jobs.get(key)
                if not job:
                    raise ValueError('Nenhum reparo de administradores foi iniciado para esta tarefa.')
                return jsonify(success=True, **job)

        with guard:
            store = store_for(username)
            task = store.get(cid)
            current = admin_repair_jobs.get(key)
            if current and current['status'] == 'running':
                return jsonify(success=True, **current)
            if task['status'] == 'running' or worker_busy(username, cid):
                return jsonify(success=False, code='admin_repair_busy',
                               error='Pause esta tarefa e aguarde o executor dela parar antes de dar admin total.'), 409
            groups = [group for group in store.groups(cid)
                      if all(group.get(field) for field in ('channel_id', 'access_hash', 'creator'))]
            if not groups:
                raise ValueError('Esta tarefa não possui grupos criados para reparar.')
            locks = get_locks(username)
            conflicts = (
                ('group_visibility', 'Aguarde a verificação de grupos terminar.'),
                ('warming', 'Aguarde o aquecimento terminar.'),
                ('addition', 'Aguarde a adição de membros terminar.'),
                ('group_factory', 'Aguarde a criação de grupos terminar.'),
            )
            for lock_name, message in conflicts:
                if locks.get(lock_name):
                    raise ValueError(message)
            if locks.get('active_tasks'):
                raise ValueError('Aguarde as tarefas de adição terminarem.')
            manager = get_sessions(username)
            saved = {row['session_name']: row for row in manager.load_sessions(force_reload=True)}
            api = get_api()
            if not all(api):
                raise ValueError('Configure sua API primeiro.')
            job = {
                'status': 'running', 'total': len(groups), 'completed': 0,
                'successful': 0, 'updated': 0, 'unchanged': 0, 'failures': [],
            }
            admin_repair_jobs[key] = job
            group_actions_busy.add(username)
            set_lock('group_campaign', True, username=username)

        def work():
            try:
                for group in groups:
                    failure = ''
                    result = None
                    info = saved.get(group['creator'])
                    if not creator_session_available(info):
                        failure = 'Sessão criadora indisponível.'
                    else:
                        try:
                            with guard:
                                pool = connection_pools.get(username)
                                if pool is None:
                                    pool = connection_pools[username] = CampaignConnectionPool()
                            gateway = pool.attach(TelegramCampaignGateway(
                                get_paths(username), {group['creator']: info}, api))

                            async def run():
                                try:
                                    return await gateway.repair_admins(group)
                                finally:
                                    await gateway.close()

                            result = asyncio.run(run())
                            if result['errors']:
                                failure = '; '.join(result['errors'])
                        except Exception as error:
                            failure = admin_repair_error(error)
                    with guard:
                        job['completed'] += 1
                        if result:
                            job['updated'] += result['updated']
                            job['unchanged'] += result.get('unchanged', 0)
                        if failure:
                            job['failures'].append(f"{group['title']}: {failure}")
                        else:
                            job['successful'] += 1
                    store.event(cid, f"Grupo {group['slot']}: " + (
                        f"reparo de administradores concluído ({result['updated']} atualizado(s), {result.get('unchanged', 0)} já completo(s))."
                        if not failure else f"reparo de administradores incompleto: {failure}"))
            finally:
                with guard:
                    job['status'] = 'complete'
                    group_actions_busy.discard(username)
                    refresh_worker_lock(username)

        threading.Thread(target=work, name=f'admin-repair-{username}-{cid}', daemon=True).start()
        return jsonify(success=True, **job), 202

    @app.route('/api/group-campaigns/<int:cid>/groups/<int:gid>/ownership', defaults={'check_only': False}, methods=['POST'])
    @app.route('/api/group-campaigns/<int:cid>/groups/<int:gid>/ownership/check', defaults={'check_only': True}, methods=['POST'])
    @endpoint
    def campaign_ownership_api(cid, gid, check_only):
        username = session['username']
        payload = request.get_json(silent=True) or {}
        password = payload.get('password', '')
        with guard:
            if worker_busy(username):
                raise ValueError('Pause e aguarde a operação atual terminar antes de transferir a posse.')
            store = store_for(username)
            task = store.get(cid)
            if task['status'] == 'running':
                raise ValueError('Pause a tarefa antes de transferir a posse.')
            group = next((group for group in store.groups(cid) if group['id'] == gid), None)
            if not group or not all(group.get(key) for key in ('channel_id', 'access_hash', 'creator')):
                raise ValueError('Grupo criado/vinculado não encontrado nesta tarefa.')
            if group['deletion_status'] in {'pending', 'unknown'}:
                raise ValueError('Resolva a exclusão pendente antes de transferir a posse.')
            previous = store.ownership(gid)
            target = ''
            if check_only:
                if not previous:
                    raise ValueError('Não há transferência registrada para consultar.')
            else:
                if previous and previous['status'] != 'failed':
                    raise ValueError('Já existe uma transferência registrada. Consulte o resultado antes de continuar.')
                target = admin_username(payload.get('username'))
                if not target or not isinstance(password, str) or not password:
                    raise ValueError('Informe o @username do novo dono e a senha de verificação em duas etapas da conta criadora.')
                if payload.get('confirmed') is not True:
                    raise ValueError('Confirme que deseja passar a posse deste grupo ao usuário informado.')
            allowed, message = check_lock('group_factory', username=username)
            if not allowed or get_locks(username).get('extraction'):
                raise ValueError(message if not allowed else 'Aguarde a extração terminar.')
            manager = get_sessions(username)
            saved = {row['session_name']: row for row in manager.load_sessions(force_reload=True)}
            creator = group['creator']
            info = saved.get(creator)
            if not info or not info.get('active', True) or info.get('status', 'active') != 'active' or manager.is_session_flooded(creator):
                raise ValueError('A sessão criadora está indisponível.')
            api = get_api()
            if not all(api):
                raise ValueError('Configure sua API primeiro.')
            gateway = TelegramCampaignGateway(get_paths(username), {creator: info}, api)
            set_lock('group_campaign', True, username=username)
            group_actions_busy.add(username)

        sent = False

        def before_send(user_id, access_hash):
            nonlocal sent
            store.begin_ownership(gid, target, user_id, access_hash)
            sent = True

        async def run():
            try:
                if check_only:
                    return await asyncio.wait_for(gateway.check_ownership(group, previous), timeout=60)
                await asyncio.wait_for(gateway.transfer_ownership(group, target, password, before_send), timeout=60)
                return 'confirmed'
            finally:
                # Disconnect errors must not hide a confirmed Telegram response.
                try:
                    await asyncio.wait_for(gateway.close(), timeout=10)
                except Exception:
                    pass

        try:
            status = asyncio.run(run())
            store.finish_ownership(gid, status)
            recipient = previous['username'] if check_only else target
            message = {
                'confirmed': f'Posse transferida para @{recipient}. A tarefa permanece pausada.',
                'failed': 'A sessão criadora ainda é dona do grupo. Você pode corrigir os dados e tentar novamente.',
                'unknown': 'Resultado ainda não confirmado. Confira a posse no Telegram e consulte novamente.',
            }[status]
            store.event(cid, f"Grupo {group['slot']}: {message}")
            return jsonify(success=True, status=status, message=message)
        except Exception as error:
            if sent:
                from telethon.errors import RPCError
                definite = isinstance(error, RPCError) and getattr(error, 'code', 500) in {400, 401, 403, 404, 420}
                store.finish_ownership(gid, 'failed' if definite else 'unknown')
            message = ownership_error(error)
            store.event(cid, f"Grupo {group['slot']}: transferência de posse: {message}")
            return jsonify(success=False, error=message), 400
        finally:
            password = None
            payload.clear()
            with guard:
                group_actions_busy.discard(username)
                set_lock('group_campaign', False, username=username)

    @app.route('/api/group-campaigns/<int:cid>/settings', methods=['PUT'])
    @endpoint
    def campaign_settings_api(cid):
        username = session['username']
        with guard:
            if worker_busy(username):
                raise ValueError('Pause e aguarde a operação atual terminar antes de editar limites ou intervalos')
            store = store_for(username)
            task = store.get(cid)
            if task['status'] == 'running':
                raise ValueError('Pause a tarefa antes de editar limites ou intervalos')
            settings = task['settings']
            payload = request.get_json() or {}
            if 'daily_limit' in payload:
                settings['daily_limit'] = integer(payload['daily_limit'], 'Limite diário')
            if 'delay_min' in payload or 'delay_max' in payload:
                minimum = integer(payload.get('delay_min', settings.get('delay_min', 60)), 'Intervalo mínimo (segundos)', high=3600)
                maximum = integer(payload.get('delay_max', settings.get('delay_max', minimum)), 'Intervalo máximo (segundos)', high=3600)
                if maximum < minimum:
                    raise ValueError('O intervalo máximo deve ser maior ou igual ao mínimo')
                settings.update(delay=minimum, delay_min=minimum, delay_max=maximum)
            with store.db() as conn:
                conn.execute('UPDATE campaigns SET settings=? WHERE id=?', (json.dumps(settings), cid))
        return jsonify(success=True)

    @app.route('/api/group-campaigns/<int:cid>/<action>', methods=['POST'])
    @endpoint
    def campaign_action_api(cid, action):
        username = session['username']
        store = store_for(username)
        task = store.get(cid)
        if action == 'pause':
            with guard:
                store.state(cid, 'paused')
            return jsonify(success=True)
        if action != 'start':
            raise ValueError('Ação inválida')
        start_worker(username, cid)
        return jsonify(success=True)

    supervisor = CampaignSupervisor(restore_saved_campaigns)
    app.extensions['group_campaigns'] = supervisor
    return supervisor

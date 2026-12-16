# SPDX-License-Identifier: GPL-3.0-only
"""Station-source password lock, user management and per-user permissions.

Ported from the 真果鉴 app's ``SourceSite`` / ``LocalStore`` / ``LocalProfile``
semantics (lib/models.dart, lib/local_store.dart, lib/local_profiles.dart).

The rules being reproduced, verbatim from the upstream design:

* The station list is split into ``primary`` (visible without a password) and
  ``restricted`` (hidden until unlocked).  Primary = 红果、韩小圈、鬼片、青空.
* Enabling the lock is a separate first step.  Before it is enabled the hidden
  stations are hidden *and* there is nowhere to type a password -- the first
  thing a user must do is set one, which then leaves them unlocked.
* Unlocking lasts for the current session only.  Restarting hides them again.
* Restricted users hold an explicit whitelist of station ids.  Newly added
  stations are therefore *not* granted to them automatically; an admin ticks
  the new station in 用户管理.
* There is no default or backdoor password.  Losing the password means the
  hidden stations stay hidden.

Storage is a single JSON document in the add-on profile, written atomically.
The password is never stored: only a random 16-byte salt and a slow
HMAC-SHA256 derivation of it.
"""
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import time

CONFIG_FILE = 'access.json'
# Identity of the current Kodi session.  The playback service rewrites it every
# time it starts, which is what makes a restart re-hide the locked stations.
SESSION_FILE = 'session.json'
SCHEMA = 1

# Password rules, kept identical to the upstream app: 3 to 12 digits.
PIN_PATTERN = re.compile(r'^\d{3,12}$')
# Slow by design: the derivation is the only thing standing between the hidden
# stations and someone poking at the settings file.
PIN_ROUNDS = 120000
SALT_BYTES = 16

# Rate limiting: after this many wrong attempts a cooldown kicks in, and it
# doubles per further failure up to a ceiling.
FAIL_LIMIT = 3
MAX_COOLDOWN = 30.0

# The canonical station list.  ``primary`` ids are always visible; the rest are
# hidden until the lock is unlocked.  Order defines the UI order.
STATIONS = (
    # id, name, restricted
    ('hongguo', '红果', False),
    ('hanxiaoquan', '韩小圈', False),
    ('guipian', '鬼片', False),
    ('sorani', '青空', False),
    ('huangdou', '黄豆', True),
    ('huangju', '剧果', True),
    ('yeguo', '野果', True),
    ('dsd', '帝果', True),
    ('huangguo-video', '黄果视频', True),
    ('huangguoai', '黄果AI', True),
    ('cloudfront', '黄果旧版', True),
)
PRIMARY_IDS = tuple(station[0] for station in STATIONS if not station[2])
RESTRICTED_IDS = tuple(station[0] for station in STATIONS if station[2])
ALL_IDS = tuple(station[0] for station in STATIONS)
NAMES = {station[0]: station[1] for station in STATIONS}

ADMIN_ID = 'default'
MAX_USERS = 20


class GateError(Exception):
    """A user-readable error from the access layer."""


def _str(value):
    return '' if value is None else str(value)


def session_path(profile):
    return os.path.join(profile, SESSION_FILE)


def read_session(profile):
    """Token identifying the current Kodi run.

    The playback service rewrites this file every time it starts, so a restart
    produces a new token.  It is created on demand so the lock also works when
    the playback service has not been started yet.
    """
    path = session_path(profile)
    try:
        with open(path, 'r', encoding='utf-8') as source:
            token = _str(json.loads(source.read(4096)).get('token'))
        if re.fullmatch(r'[0-9a-f]{32}', token):
            return token
    except (OSError, ValueError, AttributeError):
        pass
    return reset_session(profile)


def reset_session(profile):
    """Start a new logical session; called by the service at startup."""
    token = secrets.token_hex(16)
    path = session_path(profile)
    temporary = path + '.' + secrets.token_hex(6) + '.tmp'
    try:
        os.makedirs(profile, exist_ok=True)
        with open(temporary, 'w', encoding='utf-8') as output:
            json.dump({'token': token, 'started': time.time()}, output)
        os.replace(temporary, path)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.remove(temporary)
    return token


def station_name(source_id):
    return NAMES.get(_str(source_id), _str(source_id))


def is_known(source_id):
    return _str(source_id) in NAMES


def is_restricted(source_id):
    return _str(source_id) in RESTRICTED_IDS


def derive_pin(pin, salt):
    """Upstream's derivation: HMAC-SHA256 chain, XOR-folded, 120000 rounds.

    This is PBKDF1-shaped rather than PBKDF2.  It is reproduced exactly so a
    password hash written by another 真果鉴 client stays valid; the cost is
    deliberate and the result is compared in constant time.
    """
    key = hmac.new(pin.encode('utf-8'), digestmod=hashlib.sha256)
    value = key.copy()
    value.update(salt.encode('utf-8') + b'\x00\x00\x00\x01')
    current = bytearray(value.digest())
    result = bytearray(current)
    for _ in range(1, PIN_ROUNDS):
        current = bytearray(hmac.new(pin.encode('utf-8'), bytes(current), hashlib.sha256).digest())
        for index in range(len(result)):
            result[index] ^= current[index]
    return bytes(result).hex()


def _equal(left, right):
    return hmac.compare_digest(_str(left), _str(right))


class User(object):
    """One local user.  ``sources`` is a whitelist, not a blacklist."""

    def __init__(self, identifier, name, admin=False, sources=(), download=True,
                 salt='', pin_hash=''):
        self.id = _str(identifier)
        self.name = _str(name) or self.id
        self.admin = bool(admin)
        self.sources = [item for item in sources if is_known(item)]
        self.download = bool(download)
        self.salt = _str(salt)
        self.pin_hash = _str(pin_hash)

    @property
    def protected(self):
        return bool(self.salt and self.pin_hash)

    def allows(self, source_id):
        # The admin always gets everything, including stations added later.
        return self.admin or _str(source_id) in self.sources

    def to_json(self):
        return {'id': self.id, 'name': self.name, 'admin': self.admin,
                'sources': list(self.sources), 'download': self.download,
                'salt': self.salt, 'pinHash': self.pin_hash}

    @classmethod
    def from_json(cls, value):
        if not isinstance(value, dict):
            return None
        identifier = _str(value.get('id')).strip()
        if not identifier:
            return None
        # The admin is whoever holds the reserved id; nothing else can be admin.
        admin = identifier == ADMIN_ID
        return cls(identifier, _str(value.get('name')) or identifier, admin,
                   value.get('sources') if isinstance(value.get('sources'), list) else (),
                   value.get('download') is not False,
                   _str(value.get('salt')), _str(value.get('pinHash')))


class Access(object):
    """Gate state, users and permissions, persisted as one JSON document."""

    def __init__(self, profile, logger=None):
        self.profile = profile
        self.logger = logger or (lambda message: None)
        self.path = os.path.join(profile, CONFIG_FILE)
        self.users = [User(ADMIN_ID, '管理员', admin=True, sources=list(ALL_IDS))]
        self.active = ADMIN_ID
        # Gate: four fields, exactly like the app.  ``enabled`` means a password
        # exists; ``off`` means the admin chose "no password, show everything".
        self.enabled = False
        self.off = False
        self.salt = ''
        self.hash = ''
        # Unlock is session state.  In the app that is just a field, but in Kodi
        # every navigation is a brand-new short-lived process, so an in-memory
        # flag would be forgotten the moment the user clicks anything.  The
        # unlock is therefore recorded together with the identity of the
        # playback-service instance that was running at the time: a fresh Kodi
        # session starts a fresh service with a new random token, the recorded
        # value stops matching, and the hidden stations hide themselves again.
        self.unlocked_token = ''
        self._session = None
        self._failures = 0
        self._cooldown = 0.0
        self._stamp = 0.0
        self._checked = 0.0
        self.load()

    @property
    def session(self):
        """The current Kodi run. Read from disk unless explicitly bound."""
        if self._session is None:
            self._session = read_session(self.profile)
        return self._session

    @session.setter
    def session(self, value):
        self._session = value

    # -- persistence ------------------------------------------------------
    def load(self):
        try:
            with contextlib.suppress(OSError):
                self._stamp = os.path.getmtime(self.path)
            with open(self.path, 'r', encoding='utf-8') as source:
                raw = json.loads(source.read(1 << 20))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        rows = raw.get('users')
        users = [User.from_json(row) for row in rows] if isinstance(rows, list) else []
        users = [user for user in users if user is not None]
        if not any(user.admin for user in users):
            users.insert(0, User(ADMIN_ID, '管理员', admin=True, sources=list(ALL_IDS)))
        self.users = users
        active = _str(raw.get('active'))
        self.active = active if any(user.id == active for user in users) else self.admin.id
        salt, digest = _str(raw.get('gateSalt')), _str(raw.get('gateHash'))
        # A corrupt record must fail closed (stay hidden), never open.
        valid = (raw.get('gateEnabled') is True
                 and re.fullmatch(r'[a-f0-9]{32}', salt)
                 and re.fullmatch(r'[a-f0-9]{64}', digest))
        self.enabled = bool(valid)
        self.off = (not valid) and raw.get('gateOff') is True
        self.salt = salt if valid else ''
        self.hash = digest if valid else ''
        self.unlocked_token = _str(raw.get('gateUnlocked')) if valid else ''

    def save(self):
        payload = {'schema': SCHEMA, 'users': [user.to_json() for user in self.users],
                   'active': self.active, 'gateEnabled': self.enabled,
                   'gateOff': self.off, 'gateSalt': self.salt, 'gateHash': self.hash,
                   'gateUnlocked': self.unlocked_token}
        temporary = self.path + '.' + secrets.token_hex(6) + '.tmp'
        try:
            with open(temporary, 'w', encoding='utf-8') as output:
                json.dump(payload, output, ensure_ascii=False, separators=(',', ':'))
            os.replace(temporary, self.path)
            with contextlib.suppress(OSError):
                self._stamp = os.path.getmtime(self.path)
        finally:
            with contextlib.suppress(OSError):
                os.remove(temporary)

    def refresh(self, max_age=0.0):
        """Re-read the document when another process has written it.

        Called on the hot path (every listing), so it is bounded to one stat
        per ``max_age`` seconds.  Cheap enough to stay correct across the
        plugin/service process split without a shared lock.
        """
        now = time.monotonic()
        if max_age and now - getattr(self, '_checked', 0.0) < max_age:
            return False
        self._checked = now
        try:
            stamp = os.path.getmtime(self.path)
        except OSError:
            return False
        if stamp == self._stamp:
            return False
        keep = self._session
        self.load()
        self._session = keep
        return True

    def bind_session(self, token):
        """Pin this instance to a specific session token (used by the UI)."""
        self._session = _str(token) or None

    def _log(self, message):
        with contextlib.suppress(Exception):
            self.logger(message)

    # -- users ------------------------------------------------------------
    @property
    def admin(self):
        return next((user for user in self.users if user.admin), self.users[0])

    @property
    def current(self):
        return next((user for user in self.users if user.id == self.active), self.admin)

    def is_admin(self):
        return self.current.admin

    def require_admin(self):
        if not self.current.admin:
            raise GateError('仅管理员可以修改此设置')

    def add_user(self, name, sources, download=True, pin=''):
        """Create a restricted user.  Returns the new user."""
        self.require_admin()
        clean = _str(name).strip()
        if not clean or len(clean) > 40:
            raise GateError('用户名需要 1 至 40 个字符')
        for source in sources:
            if not is_known(source):
                raise GateError('站源无效：' + _str(source))
        # Guarding station access with per-user passwords only makes sense once
        # the admin account itself is protected.
        if not self.admin.protected:
            raise GateError('请先为管理员设置密码，再创建或修改其他用户')
        if len(self.users) >= MAX_USERS:
            raise GateError('最多支持 {} 个本地用户'.format(MAX_USERS))
        identifier = secrets.token_hex(8)
        while any(user.id == identifier for user in self.users):
            identifier = secrets.token_hex(8)
        user = User(identifier, clean, sources=list(sources), download=download)
        if pin:
            if len(pin) < 6 or len(pin) > 128:
                raise GateError('密码需要 6 至 128 个字符')
            user.salt = secrets.token_hex(SALT_BYTES)
            user.pin_hash = derive_pin(pin, user.salt)
        self.users.append(user)
        self.users.sort(key=lambda item: (not item.admin, item.name))
        self.save()
        return user

    def update_user(self, identifier, name=None, sources=None, download=None,
                    pin=None, clear_pin=False):
        """Edit a user.  ``sources`` is written exactly as given: a station
        added in a later release is never granted implicitly."""
        self.require_admin()
        user = next((item for item in self.users if item.id == identifier), None)
        if user is None:
            raise GateError('用户不存在')
        if name is not None:
            clean = _str(name).strip()
            if not clean or len(clean) > 40:
                raise GateError('用户名需要 1 至 40 个字符')
            user.name = clean
        if sources is not None:
            for source in sources:
                if not is_known(source):
                    raise GateError('站源无效：' + _str(source))
            user.sources = list(sources)
        if download is not None:
            user.download = bool(download)
        if clear_pin:
            if user.admin and len(self.users) > 1:
                raise GateError('存在其他用户时不能取消管理员密码')
            user.salt = ''
            user.pin_hash = ''
        elif pin:
            if len(pin) < 6 or len(pin) > 128:
                raise GateError('密码需要 6 至 128 个字符')
            user.salt = secrets.token_hex(SALT_BYTES)
            user.pin_hash = derive_pin(pin, user.salt)
        if not user.admin and not self.admin.protected:
            raise GateError('请先为管理员设置密码，再创建或修改其他用户')
        self.save()
        return user

    def delete_user(self, identifier):
        self.require_admin()
        if identifier == ADMIN_ID:
            raise GateError('不能删除管理员')
        self.users = [user for user in self.users if user.id != identifier]
        if self.active == identifier:
            self.active = self.admin.id
        self.save()

    def switch_user(self, identifier, pin=''):
        target = next((item for item in self.users if item.id == identifier), None)
        if target is None:
            raise GateError('用户不存在')
        self._check_user_pin(target, pin)
        self.active = identifier
        # Switching user drops the unlock: the new user may only hold a
        # whitelist, and only "no password" keeps everything visible.
        self.unlocked_token = ''
        self._failures = 0
        self._cooldown = 0.0
        self.save()
        return target

    def _check_user_pin(self, user, pin):
        if not user.protected:
            return
        if self._cooldown_remaining() > 0:
            raise GateError('密码输入过于频繁，请稍后再试')
        actual = derive_pin(_str(pin), user.salt)
        if not _equal(actual, user.pin_hash):
            self._failures += 1
            if self._failures >= FAIL_LIMIT:
                self._cooldown = time.monotonic() + min(self._failures * 2.0, MAX_COOLDOWN)
            raise GateError('密码不正确')
        self._failures = 0
        self._cooldown = 0.0

    # -- gate -------------------------------------------------------------
    def _cooldown_remaining(self):
        return max(0.0, self._cooldown - time.monotonic())

    def gate_enabled(self):
        return self.enabled

    def gate_off(self):
        return self.off

    def sources_unlocked(self):
        """True when the hidden stations should be shown right now."""
        if self.off:
            return True
        # The recorded token must match the service instance this UI is talking
        # to; a Kodi restart produces a new token and re-hides the stations.
        return bool(self.unlocked_token) and self.unlocked_token == self.session

    def enable_gate(self, pin):
        """Set (or replace) the lock password and unlock immediately."""
        self.require_admin()
        value = _str(pin).strip()
        if not PIN_PATTERN.fullmatch(value):
            raise GateError('密码需要 3 至 12 位数字')
        self.salt = secrets.token_hex(SALT_BYTES)
        self.hash = derive_pin(value, self.salt)
        self.enabled = True
        self.off = False
        self.unlocked_token = self.session
        self._failures = 0
        self._cooldown = 0.0
        self.save()
        self._log('source gate enabled')

    def unlock(self, pin):
        if not self.enabled:
            # Exactly the upstream behaviour: with no password set there is
            # nowhere to type one.
            raise GateError('尚未启用站源密码锁')
        if self._cooldown_remaining() > 0:
            raise GateError('密码输入过于频繁，请稍后再试')
        actual = derive_pin(_str(pin), self.salt)
        if not _equal(actual, self.hash):
            self._failures += 1
            if self._failures >= FAIL_LIMIT:
                self._cooldown = time.monotonic() + min(self._failures * 2.0, MAX_COOLDOWN)
            raise GateError('密码不正确')
        self._failures = 0
        self._cooldown = 0.0
        self.unlocked_token = self.session
        self.save()
        self._log('source gate unlocked')
        return True

    def lock(self):
        """Re-hide the restricted stations; no password needed."""
        if not self.enabled or not self.sources_unlocked():
            return False
        self.unlocked_token = ''
        self.save()
        self._log('source gate locked')
        return True

    def disable_gate(self):
        """Stop using a password and show every station from now on."""
        self.require_admin()
        self.enabled = False
        self.off = True
        self.salt = ''
        self.hash = ''
        self.unlocked_token = ''
        self.save()
        self._log('source gate disabled')
        return True

    # -- visibility -------------------------------------------------------
    def allows_source(self, source_id):
        """The single rule that decides whether a station is usable."""
        self.refresh(max_age=1.0)
        source_id = _str(source_id)
        if not is_known(source_id):
            return False
        if not self.current.allows(source_id):
            return False
        return self.off or self.sources_unlocked() or source_id in PRIMARY_IDS

    def visible_ids(self):
        return [station[0] for station in STATIONS if self.allows_source(station[0])]

    def visible(self):
        return [station for station in STATIONS if self.allows_source(station[0])]

    def cooldown(self):
        return int(self._cooldown_remaining())

    def summary(self):
        return {'enabled': self.enabled, 'off': self.off,
                'unlocked': self.sources_unlocked(),
                'visible': len(self.visible_ids()), 'total': len(ALL_IDS),
                'user': self.current.name, 'admin': self.current.admin}

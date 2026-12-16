# SPDX-License-Identifier: GPL-3.0-only
"""Small, transactional local catalog and watch-state store shared with service."""
import contextlib
import json
import os
import sqlite3
import time


class Store:
    def __init__(self, profile):
        os.makedirs(profile, exist_ok=True)
        self.path = os.path.join(profile, 'library.sqlite3')
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS favorites (
                    id TEXT PRIMARY KEY, card TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS catalog (
                    id TEXT PRIMARY KEY, detail TEXT NOT NULL, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS progress (
                    series_id TEXT NOT NULL, episode_id TEXT NOT NULL,
                    number INTEGER NOT NULL, position REAL NOT NULL,
                    duration REAL NOT NULL, completed INTEGER NOT NULL,
                    card TEXT NOT NULL, updated REAL NOT NULL,
                    PRIMARY KEY(series_id, episode_id));
                CREATE INDEX IF NOT EXISTS progress_updated ON progress(updated);
                CREATE TABLE IF NOT EXISTS searches (
                    keyword TEXT NOT NULL, content_type TEXT NOT NULL,
                    updated REAL NOT NULL, PRIMARY KEY(keyword, content_type));
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL);
            ''')

    @contextlib.contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))

    def detail(self, series_id, max_age=1800):
        with self.connect() as db:
            row = db.execute('SELECT detail, updated FROM catalog WHERE id=?', (series_id,)).fetchone()
        if row and time.time() - row['updated'] <= max_age:
            try:
                return json.loads(row['detail'])
            except ValueError:
                pass
        return None

    def cache_detail(self, value):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO catalog VALUES(?,?,?)',
                       (value['series']['id'], self.encode(value), time.time()))
            db.execute('DELETE FROM catalog WHERE id NOT IN (SELECT id FROM catalog ORDER BY updated DESC LIMIT 200)')

    def clear_cache(self):
        with self.connect() as db:
            db.execute('DELETE FROM catalog')
            db.execute('DELETE FROM kv')

    def kv_get(self, key, ttl):
        with self.connect() as db:
            row = db.execute('SELECT value, updated FROM kv WHERE key=?', (key,)).fetchone()
        if row and time.time() - row['updated'] <= ttl:
            try:
                return json.loads(row['value'])
            except (ValueError, TypeError):
                pass
        return None

    def kv_set(self, key, value):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO kv VALUES(?,?,?)', (key, self.encode(value), time.time()))
            db.execute('DELETE FROM kv WHERE rowid NOT IN (SELECT rowid FROM kv ORDER BY updated DESC LIMIT 200)')

    def favorites(self):
        with self.connect() as db:
            return [json.loads(row[0]) for row in db.execute('SELECT card FROM favorites ORDER BY updated DESC')]

    def is_favorite(self, series_id):
        with self.connect() as db:
            return db.execute('SELECT 1 FROM favorites WHERE id=?', (series_id,)).fetchone() is not None

    def toggle_favorite(self, card):
        with self.connect() as db:
            if db.execute('SELECT 1 FROM favorites WHERE id=?', (card['id'],)).fetchone():
                db.execute('DELETE FROM favorites WHERE id=?', (card['id'],))
                return False
            if db.execute('SELECT COUNT(*) FROM favorites').fetchone()[0] >= 500:
                raise ValueError('收藏已达 500 部，请先移除部分收藏')
            db.execute('INSERT INTO favorites VALUES(?,?,?)', (card['id'], self.encode(card), time.time()))
            return True

    def remember_search(self, keyword, content_type):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO searches VALUES(?,?,?)', (keyword, content_type, time.time()))
            db.execute('DELETE FROM searches WHERE rowid NOT IN (SELECT rowid FROM searches ORDER BY updated DESC LIMIT 40)')

    def searches(self, content_type):
        with self.connect() as db:
            return [row[0] for row in db.execute('SELECT keyword FROM searches WHERE content_type=? ORDER BY updated DESC LIMIT 20', (content_type,))]

    def episode_progress(self, series_id, episode_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM progress WHERE series_id=? AND episode_id=?', (series_id, episode_id)).fetchone()
        return dict(row) if row else None

    def series_progress(self, series_id):
        with self.connect() as db:
            return {row['episode_id']: dict(row) for row in db.execute('SELECT * FROM progress WHERE series_id=?', (series_id,))}

    def latest_progress_many(self, series_ids):
        """Latest progress row per series id; unknown ids are simply absent.

        The poster wall needs each card's resume point (theatre/ranking cards
        used to render as unwatched even mid-series).  One query per id on a
        single connection: the table is small and the ids are at most a screen
        full, so a clever JOIN would buy nothing.
        """
        found = {}
        with self.connect() as db:
            for series_id in set(str(value) for value in series_ids if value):
                row = db.execute(
                    'SELECT * FROM progress WHERE series_id=? ORDER BY updated DESC LIMIT 1',
                    (series_id,)).fetchone()
                if row:
                    found[series_id] = dict(row)
        return found

    def recent(self):
        with self.connect() as db:
            rows = db.execute('''SELECT p.* FROM progress p WHERE p.rowid = (
                SELECT q.rowid FROM progress q WHERE q.series_id=p.series_id ORDER BY q.updated DESC LIMIT 1
                ) ORDER BY p.updated DESC LIMIT 200''').fetchall()
        return [dict(row, series=json.loads(row['card'])) for row in rows]

    def save_progress(self, meta, position, duration, completed=False):
        # Only the player service calls this after AV has actually started.
        position, duration = max(0.0, float(position)), max(0.0, float(duration))
        completed = bool(completed or (duration > 0 and position >= max(duration * .95, duration - 10)))
        card = meta['series']
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?,?,?)', (
                card['id'], meta['episode_id'], int(meta['number']), position, duration,
                int(completed), self.encode(card), time.time()))
            db.execute('DELETE FROM progress WHERE rowid NOT IN (SELECT rowid FROM progress ORDER BY updated DESC LIMIT 5000)')

    def remove_history(self, series_id):
        with self.connect() as db:
            db.execute('DELETE FROM progress WHERE series_id=?', (series_id,))

    def backup(self):
        """Export favorites and watch history to a user-visible JSON file."""
        with self.connect() as db:
            favorites = [json.loads(row[0]) for row in db.execute('SELECT card FROM favorites')]
            progress = [dict(row) for row in db.execute(
                'SELECT series_id, episode_id, number, position, duration, completed, card, updated '
                'FROM progress')]
        directory = os.path.join(os.path.dirname(self.path), 'backup')
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, 'hongguo_backup_{}.json'.format(
            time.strftime('%Y%m%d_%H%M%S')))
        payload = {'version': 1, 'favorites': favorites, 'progress': progress}
        temporary = path + '.tmp'
        try:
            with open(temporary, 'w', encoding='utf-8') as output:
                json.dump(payload, output, ensure_ascii=False)
            os.replace(temporary, path)
        finally:
            with contextlib.suppress(OSError):
                os.remove(temporary)
        return path

    def latest_backup(self):
        directory = os.path.join(os.path.dirname(self.path), 'backup')
        if not os.path.isdir(directory):
            return None
        matches = [os.path.join(directory, name) for name in os.listdir(directory)
                   if name.startswith('hongguo_backup_') and name.endswith('.json')]
        return max(matches, key=os.path.getmtime) if matches else None

    def restore(self, path):
        """Import a backup file. Returns the number of records restored."""
        with open(path, encoding='utf-8') as source:
            payload = json.loads(source.read(8 * 1024 * 1024))
        if not isinstance(payload, dict) or payload.get('version') != 1:
            raise ValueError('备份文件格式不正确')
        now = time.time()
        added = 0
        with self.connect() as db:
            for card in payload.get('favorites', []):
                if isinstance(card, dict) and card.get('id') and card.get('title'):
                    db.execute('INSERT OR IGNORE INTO favorites VALUES(?,?,?)',
                               (str(card['id']), self.encode(card), now))
                    added += 1
            for row in payload.get('progress', []):
                if not (isinstance(row, dict) and row.get('series_id') and row.get('episode_id')):
                    continue
                card = row.get('card')
                try:
                    card_obj = json.loads(card) if isinstance(card, str) else {}
                except (ValueError, TypeError):
                    card_obj = {}
                if not (isinstance(card_obj, dict) and card_obj.get('title')):
                    continue
                db.execute('INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?,?,?)', (
                    str(row['series_id']), str(row['episode_id']),
                    max(1, int(row.get('number', 1))),
                    max(0.0, float(row.get('position', 0))),
                    max(0.0, float(row.get('duration', 0))),
                    int(1 if row.get('completed') else 0),
                    self.encode(card_obj), float(row.get('updated', now))))
                added += 1
        return added

"""Rebuildable read data; original entries and AI assessments remain in their own stores."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import threading

LOG = logging.getLogger(__name__)
VERSION = hashlib.sha256(b''.join(Path(__file__).with_name(name).read_bytes()
                                for name in ('core.py', 'topics.py'))).hexdigest()
DATES = ('published', 'updated', 'first_seen', 'date', 'publication_date', 'read_modified')


def _parse_utc(value):
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def database_stamp(path):
    stamps = []
    for file in (Path(path), Path(str(path) + '-wal')):
        try:
            stat = file.stat()
            stamps.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except FileNotFoundError:
            stamps.append(None)
    return tuple(stamps)


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      default=lambda v: v.isoformat() if isinstance(v, datetime) else sorted(v))


def unpacked(value):
    item = json.loads(value)
    if item is not None:
        for name in DATES:
            item[name] = _parse_utc(item.get(name)) if item.get(name) else None
        item['author_keys'] = set(item['author_keys'])
        item['refs'] = [tuple(ref) for ref in item['refs']]
    return item


def _clone_entries(items):
    return [
        {**item,
         'sources': list(item['sources']),
         'topics': list(item['topics']),
         'ecosystems': list(item['ecosystems']),
         'refs': list(item['refs']),
         'author_keys': set(item['author_keys']),
         'paper_versions': list(item['paper_versions']),
         'paper_dates': list(item['paper_dates'])}
        for item in items
    ]


class EntryCache:
    def __init__(self, radar):
        self.radar = radar
        self.database = radar.data_dir / 'entry-cache.sqlite3'
        self.lock = threading.Lock()
        self.key = self.base_key = None
        self.items = self.base = None
        with closing(sqlite3.connect(self.database, timeout=15)) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.execute('''CREATE TABLE IF NOT EXISTS entries (
                feed TEXT NOT NULL, id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                payload TEXT NOT NULL, PRIMARY KEY(feed,id))''')

    def get(self, stale_ok=False):
        config = self.radar.personalizer.load()
        settings = config['settings']
        context = packed([self.radar.personalizer.context(config),
                          {k: settings[k] for k in ('enabled', 'base_url', 'model', 'json_mode')}])
        key = (database_stamp(self.radar.database), packed(self.radar.sources),
               database_stamp(self.radar.personalizer.database), context)
        if key == self.key:
            return _clone_entries(self.items)
        # Only raw-data refreshes may serve an older snapshot; profile/model changes take effect now.
        if stale_ok and self.items is not None and self.key[1:] == key[1:]:
            if self.lock.acquire(blocking=False):
                def warm():
                    try:
                        self.rebuild(key)
                    except Exception:
                        LOG.exception('资讯缓存更新失败，保留已有页面数据')
                    finally:
                        self.lock.release()
                threading.Thread(target=warm, name='entry-cache', daemon=True).start()
            return _clone_entries(self.items)
        with self.lock:
            if key != self.key:
                self.rebuild(key)
            return _clone_entries(self.items)

    def rebuild(self, key):
        if key[:2] != self.base_key:
            self.base = self.radar.deduplicate(self.records())
            self.base_key = key[:2]
        items = self.radar.personalizer.annotate(_clone_entries(self.base))
        # Publish the complete snapshot in one assignment; request handlers receive independent copies.
        self.items, self.key = items, key

    def records(self):
        # reader 3.27 has no API to return entry tags in bulk; these are read-only schema queries.
        with closing(sqlite3.connect(self.radar.database.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            rows = db.execute('''SELECT feed,id,hex(data_hash),last_updated,first_updated,read,read_modified,important
                FROM entries ORDER BY recent_sort DESC,coalesce(published,updated,first_updated) DESC,
                feed DESC,last_updated DESC,-feed_order DESC,id DESC''').fetchall()
            tags = {}
            for feed, id, name, value in db.execute('''SELECT feed,id,key,value FROM entry_tags
                    WHERE key IN ('radar.first_seen','radar.stage','radar.paper','radar.list_entry')'''):
                tags.setdefault((feed, id), {})[name] = json.loads(value)
        with closing(sqlite3.connect(self.database)) as db:
            cached = {(feed, id): (fingerprint, payload) for feed, id, fingerprint, payload
                      in db.execute('SELECT feed,id,fingerprint,payload FROM entries')}
        active, changed, records = {}, {}, {}
        for feed, id, content_hash, updated, added, read, read_modified, important in rows:
            source = self.radar.by_url.get(feed)
            if not source or source.get('enabled', True) is False:
                continue
            ref = (feed, id)
            fingerprint = hashlib.sha256(packed([VERSION, content_hash, updated, added, source,
                                                 tags.get(ref, {})]).encode('utf-8')).hexdigest()
            active[ref] = (fingerprint, read == 1, _parse_utc(read_modified), important == 1)
            if cached.get(ref, (None,))[0] == fingerprint:
                try:
                    records[ref] = unpacked(cached[ref][1])
                    continue
                except (ValueError, KeyError, TypeError):
                    pass
            changed[ref] = source
        updates = []
        if changed:
            with self.radar.reader() as reader:
                entries = (reader.get_entries() if len(changed) > len(active) / 2 else
                           (reader.get_entry(ref, None) for ref in changed))
                for entry in entries:
                    if entry is None or (ref := (entry.feed_url, entry.id)) not in changed:
                        continue
                    item = self.radar.entry_record(entry, changed[ref], tags.get(ref, {}))
                    records[ref] = item
                    updates.append((*ref, active[ref][0], packed(item)))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany('INSERT OR REPLACE INTO entries VALUES(?,?,?,?)', updates)
            db.executemany('DELETE FROM entries WHERE feed=? AND id=?', cached.keys() - active.keys())
        result = []
        for ref, (_, read, read_modified, important) in active.items():
            item = records.get(ref)
            if item is not None:
                item.update(read=read, read_modified=read_modified, important=important)
                result.append(item)
        return result

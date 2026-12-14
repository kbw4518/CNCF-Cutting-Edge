"""Build paper snapshots from arXiv first announcements."""

from datetime import timedelta

from .arxiv_announcements import announcement_filter, announcement_window
from .core import utcnow
from .topics import canonical_url


def collect_arxiv(reader, source, zone, progress=None):
    cutoff = utcnow().replace(second=0, microsecond=0)
    local = cutoff.astimezone(zone)
    start = min(local.replace(day=1, hour=0, minute=0),
                (local - timedelta(days=local.weekday())).replace(hour=0, minute=0))
    matches = announcement_filter(source['url'])
    announcements, coverage, cutoff, history_error = announcement_window(reader, start, local, zone, progress)
    records = [{k: v for k, v in row.items() if k != 'categories'} | {'feed_url': source['url']}
               for row in announcements if matches(row)]
    new = modified = 0
    existing = {canonical_url(entry.id): entry for entry in reader.get_entries(feed=source['url'])}
    for record in records:
        old = existing.get(record['id'])
        if old:
            record['id'] = old.id
        if old and all(getattr(old, key) == record[key] for key in ('title', 'summary', 'link', 'published')) and [
                a.name for a in old.authors] == [a['name'] for a in record['authors']]:
            continue
        first = reader.get_tag(old, 'radar.first_seen', old.added.isoformat()) if old else utcnow().isoformat()
        reader.add_entry(record, overwrite=bool(old))
        reader.set_tag((source['url'], record['id']), 'radar.first_seen', first)
        new += old is None
        modified += old is not None
    reader.set_tag(source['url'], 'radar.catalogue', {
        'checked': utcnow().isoformat(), 'complete': True, 'expected': len(records),
        'ids': [r['id'] for r in records], 'start': coverage.isoformat(), 'cutoff': cutoff.isoformat(),
        'date_basis': 'announcement', 'basis': '按 arXiv 首次公开公告日期核对目录'})
    warning = (f'arXiv 公告目录已核齐 {coverage.date()} 至 {cutoff.date()}，更早的缺口将在后续采集中补齐'
               if coverage > start else None)
    return new, modified, '；'.join(filter(None, (warning, history_error))) or None

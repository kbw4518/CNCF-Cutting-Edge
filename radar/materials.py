"""Source material files live beside user supplements; databases remain in data/."""

from collections import defaultdict
import json
from pathlib import Path
import re


CATEGORIES = ('conferences', 'papers', 'frontier')
GENERATED_MARKDOWN = {'readme.md', 'missing.md', 'template.md', 'raw.md', 'collected.md', 'pdf-report.md'}


def folder_parts(source, year, issue=''):
    if source['kind'] == 'conference':
        parts = ['conferences', source['venue'], str(year)]
    elif source['kind'] in ('journal', 'arxiv') or source.get('category') == '论文':
        parts = ['papers', source.get('venue') or source['id'], str(year)]
        if issue:
            parts.append(issue)
    else:
        parts = ['frontier', source['id'], str(year)]
        if issue:
            parts.append(issue)
    if any(not re.fullmatch(r'[A-Za-z0-9_.\-]+', part) or part in ('.', '..') for part in parts):
        raise ValueError('资料目录名称无效')
    return '/'.join(parts)


def checked_folder(root, relative):
    root, folder = Path(root).resolve(), Path(root) / relative
    if not folder.resolve().is_relative_to(root) or any(
            p.is_symlink() or getattr(p, 'is_junction', lambda: False)() for p in [folder, *folder.parents]):
        raise ValueError('资料目录不允许符号链接、目录联接或越界路径')
    return folder


def migrate_legacy(project, root):
    """Move only known project-owned folders; preflight every collision before moving."""
    project, root = Path(project).resolve(), Path(root).resolve()
    moves, destinations, legacy_roots = [], set(), []
    translations = {'会议论文': 'conferences', '普通论文': 'papers', '前沿资料': 'frontier', '_历史记录': '_history'}
    for name in ('manual_papers', '资料'):
        legacy = project / name
        if not legacy.exists():
            continue
        checked_folder(project, name)
        legacy_roots.append(legacy)
        for path in legacy.rglob('*'):
            if path.is_symlink() or getattr(path, 'is_junction', lambda: False)():
                raise ValueError('旧资料目录含链接，请先移除链接再迁移')
            if not path.is_file():
                continue
            parts = path.relative_to(legacy).parts
            if name == '资料':
                target = Path(*(translations.get(part, part) for part in parts))
            elif parts[0] == 'conferences' and len(parts) >= 4:
                target = Path('conferences', parts[2], parts[1], *parts[3:])
            elif parts[0] == 'journals' and len(parts) >= 4:
                target = Path('papers', *parts[1:])
            elif parts[0] == 'arxiv' and len(parts) >= 4:
                target = Path('papers', parts[2], parts[1], *parts[3:])
            else:
                target = Path('conferences', '_history', *parts)
            destination = checked_folder(root, target)
            if destination.exists() or destination in destinations:
                raise ValueError(f'资料迁移目标已存在，原文件保留：{destination}')
            destinations.add(destination)
            moves.append((path, destination))
    for path, destination in moves:
        destination.parent.mkdir(parents=True, exist_ok=True)
        path.rename(destination)
    for legacy in legacy_roots:
        for path in sorted(legacy.rglob('*'), key=lambda p: len(p.parts), reverse=True):
            if path.is_dir():
                path.rmdir()
        legacy.rmdir()


def export_sources(radar, sources=None):
    """Export original fields, honoring the configured frontier archive cutoff."""
    from .core import atomic_text, utcnow
    buckets = defaultdict(list)
    sources = radar.sources if sources is None else sources
    with radar.reader() as reader:
        for source in sources:
            if source['kind'] == 'watch':
                continue
            # Disabled historic sources may no longer have a feed in a new database.
            if reader.get_feed(source['url'], None) is None:
                continue
            for entry in reader.get_entries(feed=source['url']):
                paper = reader.get_tag(entry, 'radar.paper', {})
                stamp = entry.published or entry.updated or entry.added
                local = stamp.astimezone(radar.zone)
                year = paper.get('year') or source.get('year') or local.year
                issue = ('v' + str(paper.get('volume', '')) + '-i' + str(paper['issue'])
                         if source['kind'] == 'journal' and paper.get('issue') else
                         'current' if source['kind'] == 'journal' else
                         '' if source['kind'] == 'conference' else local.strftime('%Y-%m'))
                folder = folder_parts(source, year, issue)
                if folder.startswith('frontier/') and local.date().isoformat() < radar.config.get('frontier_archive_since', ''):
                    continue
                buckets[folder].append({
                    'source_id': source['id'], 'source': source['name'], 'feed_url': entry.feed_url,
                    'id': entry.id, 'title': entry.title, 'url': entry.link, 'summary': entry.summary,
                    'content': [dict(type=c.type, value=c.value, language=c.language) for c in entry.content],
                    'authors': [dict(name=a.name, href=a.href, email=a.email) for a in entry.authors],
                    'published': entry.published.isoformat() if entry.published else None,
                    'updated': entry.updated.isoformat() if entry.updated else None,
                    'collected': entry.added.isoformat(), 'paper': paper,
                    'stage': reader.get_tag(entry, 'radar.stage', source.get('stage', ''))})
    total = 0
    for relative, entries in buckets.items():
        folder = checked_folder(radar.materials_root, relative)
        entries.sort(key=lambda e: (e['published'] or e['updated'] or '', e['id']))
        try:
            unchanged = json.loads((folder / 'raw.json').read_text(encoding='utf-8')).get('entries') == entries
        except (FileNotFoundError, ValueError):
            unchanged = False
        if unchanged and (folder / 'raw.md').exists():
            total += len(entries)
            continue
        atomic_text(folder / 'raw.json', json.dumps({'exported_at': utcnow().isoformat(),
                    'count': len(entries), 'entries': entries}, ensure_ascii=False, indent=2))
        lines = ['# 自动采集的原始资料', '', '系统生成；保留来源提供的摘要/正文，不经过相关性筛选。', '']
        for item in entries:
            lines += [f"## {item['title'] or '无标题'}", '', f"来源：{item['source']}",
                      f"发布时间：{item['published'] or '来源未提供'}", f"更新时间：{item['updated'] or '来源未提供'}",
                      f"收录时间：{item['collected']}", item['url'] or '', '',
                      item['summary'] or '', *[c['value'] for c in item['content']], '']
        atomic_text(folder / 'raw.md', '\n'.join(lines))
        total += len(entries)
    return {'folders': len(buckets), 'entries': total}

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import threading
import time as clock
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import requests
from reader import make_reader, UpdateError

from .topics import canonical_url, classify, plain, safe_url, title_key
from .papers import PARSERS
from .paper_dates import LABELS as PAPER_DATE_LABELS, wait_for_arxiv

ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc
LOG = logging.getLogger(__name__)


def utcnow():
    return datetime.now(UTC)


def load_github_token():
    if os.name == 'nt' and not os.environ.get('GITHUB_TOKEN'):
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
                token, _ = winreg.QueryValueEx(key, 'GITHUB_TOKEN')
        except OSError:
            return
        if isinstance(token, str) and token.strip():
            os.environ['GITHUB_TOKEN'] = token.strip()


def url_path_date(url, zone):
    match = re.search(r"/(20\d{2})[/-](0[1-9]|1[0-2])[/-](0[1-9]|[12]\d|3[01])(?:/|$|\D)", urlsplit(url).path)
    if not match:
        return None
    try:
        return datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=zone).astimezone(UTC)
    except ValueError:
        return None


def parse_time(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Each writer uses its own temporary file; replace is atomic on the same volume.
    temporary = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def collection_lock(path):
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.seek(0, 2) == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            release = lambda: (handle.seek(0), msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1))
        else:
            import fcntl
            acquire = lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = lambda: fcntl.flock(handle, fcntl.LOCK_UN)
        try:
            acquire()
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            release()


class Radar:
    def __init__(self, data_dir=None, config_path=None):
        self.config_path = Path(config_path or ROOT / "sources.json")
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        if type(self.config.get('paper_library', False)) is not bool:
            raise ValueError('paper_library 开关无效')
        if 'frontier_archive_since' in self.config:
            value = self.config['frontier_archive_since']
            if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
                raise ValueError('frontier_archive_since 须为 YYYY-MM-DD 日期')
            date.fromisoformat(value)
        self.zone = ZoneInfo(self.config.get("timezone", "Asia/Shanghai"))
        if 'daily_at' in self.config and (not isinstance(self.config['daily_at'], str) or
                not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', self.config['daily_at'])):
            raise ValueError('daily_at 须为 HH:MM 时间')
        self.sources = self.config["sources"]
        ids, urls = set(), set()
        for source in self.sources:
            if source["kind"] not in ("rss", "web", "arxiv", "conference", "journal", "github_search", "watch") or not safe_url(source["url"]):
                raise ValueError(f"无效来源配置：{source.get('id')}")
            if source['kind'] == 'web':
                from .vendor_sources import PARSERS as VENDOR_PARSERS
                if source.get('parser') not in VENDOR_PARSERS:
                    raise ValueError(f"官方网页解析器无效：{source['id']}")
            if source['kind'] == 'conference' and (source.get('parser') not in PARSERS or
                    type(source.get('year')) is not int or not 1900 <= source['year'] <= 2100 or not source.get('venue')):
                raise ValueError(f"会议解析器、届次或名称无效：{source['id']}")
            exclusions = source.get('paper_exclusions', [])
            if (not isinstance(exclusions, list) or len(exclusions) > 1000 or
                    (exclusions and source['kind'] not in ('conference', 'journal')) or any(
                    not isinstance(row, dict) or
                    any(not isinstance(row.get(key), str) or not 1 <= len(row[key]) <= 2000
                        for key in ('id', 'title', 'reason', 'evidence')) or
                    not row['id'].startswith(source['id'] + ':') or
                    type(row.get('year')) is not int or not 1900 <= row['year'] <= 2100 or
                    not safe_url(row.get('evidence', '')) for row in exclusions)):
                raise ValueError(f"论文排除依据无效：{source['id']}")
            if source.get('event_end'):
                try:
                    end = date.fromisoformat(source['event_end'])
                    if source['kind'] != 'conference' or end.year not in (source['year'], source['year'] + 1):
                        raise ValueError('会议结束日期与届次不符')
                except (ValueError, TypeError):
                    raise ValueError(f"会议结束日期无效：{source['id']}") from None
            if type(source.get('enrich_dates', False)) is not bool:
                raise ValueError(f"论文日期补全开关无效：{source['id']}")
            if type(source.get('enrich_abstracts', False)) is not bool:
                raise ValueError(f"论文摘要补全开关无效：{source['id']}")
            if source.get('edition_url_template'):
                template = source['edition_url_template']
                try:
                    example = template.format(year=2026, yy='26')
                    old_host = urlsplit(source['url']).hostname or ''
                    new_host = urlsplit(example).hostname or ''
                    same_site = old_host == new_host or (source.get('venue') == 'EuroSys' and
                        re.fullmatch(r'\d{4}\.eurosys\.org', old_host) and re.fullmatch(r'\d{4}\.eurosys\.org', new_host))
                    if source['kind'] != 'conference' or not safe_url(example) or not same_site:
                        raise ValueError('届次地址必须属于原会议官网')
                except (ValueError, KeyError, AttributeError, IndexError):
                    raise ValueError(f"会议届次模板无效：{source['id']}") from None
            if source['kind'] == 'journal' and (not re.fullmatch(r'https://api\.crossref\.org/journals/\d{4}-\d{3}[\dX]/works', source['url']) or not source.get('venue')):
                raise ValueError(f"期刊元数据地址无效：{source['id']}")
            if source.get('crossref_prefix') and (not isinstance(source['crossref_prefix'], str) or
                    not re.fullmatch(r'10\.\d{4,9}/[^\s]{1,100}\.', source['crossref_prefix']) or
                    not isinstance(source.get('crossref_title'), str) or not 1 <= len(source['crossref_title']) <= 300):
                raise ValueError(f"Crossref 论文集配置无效：{source['id']}")
            if source["id"] in ids or source["url"] in urls:
                raise ValueError(f"来源 ID 或 URL 重复：{source['id']}")
            ids.add(source["id"])
            urls.add(source["url"])
            for previous in source.get('previous_urls', []):
                if not safe_url(previous) or previous in urls:
                    raise ValueError(f"旧订阅地址无效或重复：{source['id']}")
                urls.add(previous)
        if not 15 <= self.config.get("interval_minutes", 240) <= 1440:
            raise ValueError("interval_minutes 应在 15 到 1440 之间")
        self.by_url = {s["url"]: s for s in self.sources}
        self.by_url.update({previous: s for s in self.sources for previous in s.get('previous_urls', [])})
        self.data_dir = Path(data_dir or os.environ.get("RADAR_DATA_DIR", ROOT / "data")).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        from .materials import CATEGORIES, checked_folder, migrate_legacy
        self.materials_root = self.config_path.resolve().parent / 'materials'
        for category in CATEGORIES:
            checked_folder(self.materials_root, category).mkdir(parents=True, exist_ok=True)
        migrate_legacy(self.config_path.resolve().parent, self.materials_root)
        self.database = self.data_dir / "feeds.sqlite3"
        self.running = threading.Event()
        self._start_lock = threading.Lock()
        self.initialize()
        from .personalization import Personalizer
        self.personalizer = Personalizer(self)
        from .paper_library import PaperLibrary
        self.paper_library = PaperLibrary(self)
        from .entry_cache import EntryCache
        self.entry_cache = EntryCache(self)
        self.cloud_conferences = None
        if self.config.get('cloud_conferences_enabled', False):
            from .cloud_conferences import CloudConferences
            self.cloud_conferences = CloudConferences(self)
        self.events = None
        if self.config.get('events_enabled', False):
            from .events import EventCollector
            self.events = EventCollector(self)
        self.demands = None
        if self.config.get('demands_enabled', False):
            from .demands import DemandCollector
            self.demands = DemandCollector(self)
        self.ranking_history = None
        if self.config.get('ranking_schedule'):
            from .ranking_history import RankingHistory
            settings = self.config['ranking_schedule']
            for field in ('month_since', 'week_since', 'daily_since'):
                date.fromisoformat(settings[field])
            self.ranking_history = RankingHistory(self)

    def reader(self):
        # None leaves search untouched; False rewrites every entry on each connection.
        return make_reader(str(self.database), session_timeout=(8, 25), search_enabled=None)

    def initialize(self):
        with self.reader() as reader:
            active = set()
            for source in self.sources:
                if source["kind"] == "watch" or source.get("enabled", True) is False:
                    continue
                active.add(source["url"])
                if reader.get_feed(source['url'], None) is None:
                    previous = next((url for url in source.get('previous_urls', []) if reader.get_feed(url, None)), None)
                    if previous:
                        reader.change_feed_url(previous, source['url'])
                        if source['kind'] == 'arxiv':
                            reader.delete_tag(source['url'], 'radar.catalogue', missing_ok=True)
                reader.add_feed(source["url"], exist_ok=True)
                reader.set_feed_user_title(source["url"], source["name"])
                if source["kind"] == "rss":
                    reader.enable_feed_updates(source["url"])
                else:
                    reader.disable_feed_updates(source["url"])
            for feed in reader.get_feeds():
                if feed.url not in active:
                    reader.disable_feed_updates(feed)

    def last_run(self):
        try:
            return json.loads((self.data_dir / "last-run.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def next_run(self):
        last = self.last_run()
        if last.get("status") == "running" and not last.get("finished"):
            return utcnow()
        if self.config.get('daily_at'):
            hour, minute = map(int, self.config['daily_at'].split(':'))
            due = utcnow().astimezone(self.zone).replace(hour=hour, minute=minute, second=0, microsecond=0)
            started = parse_time(last.get('started'))
            return due + timedelta(days=1) if started and started >= due else due
        started = parse_time(last.get("started"))
        return started + timedelta(minutes=self.config.get("interval_minutes", 240)) if started else utcnow()

    def save_run(self, run, throttle=0.0):
        now_mono = clock.monotonic()
        if throttle and now_mono - getattr(self, "_last_run_write", 0.0) < throttle:
            return
        self._last_run_write = now_mono
        atomic_text(self.data_dir / "last-run.json", json.dumps(run, ensure_ascii=False, indent=2))

    def set_health(self, reader, source, error=None, new=0, modified=0, warning=None, seconds=None):
        old = reader.get_tag(source["url"], "radar.health", {})
        now = utcnow().isoformat()
        health = {"attempted": now, "succeeded": old.get("succeeded") if error else now,
                  "error": error, "warning": warning, "new": new, "modified": modified,
                  "seconds": seconds}
        reader.set_tag(source["url"], "radar.health", health)
        return health

    def collect_github(self, reader, source):
        health = reader.get_tag(source["url"], "radar.health", {})
        since = (parse_time(health.get("succeeded")) or utcnow() - timedelta(days=30)) - timedelta(days=1)
        query = source["query"] + " updated:>=" + since.date().isoformat()
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "CNCFResearchRadar/1.0"}
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        new = modified = 0
        with requests.Session() as session:
            for page in range(1, 11):
                response = session.get("https://api.github.com/search/issues", params={
                    "q": query, "sort": "updated", "order": "desc", "per_page": 100, "page": page,
                }, headers=headers, timeout=(8, 25))
                if response.status_code in (403, 429):
                    raise RuntimeError("GitHub API 限流或拒绝访问；可设置 GITHUB_TOKEN 后重试，已有内容和 Atom 来源不受影响")
                response.raise_for_status()
                payload = response.json()
                if payload.get("incomplete_results") or payload.get("total_count", 0) > 1000:
                    raise RuntimeError("GitHub 搜索结果不完整或超过 1000 条；请缩小 sources.json 中的 query 后重试")
                for item in payload["items"]:
                    link = safe_url(item.get("html_url"))
                    if not link:
                        continue
                    old = reader.get_entry((source["url"], link), None)
                    updated = parse_time(item["updated_at"])
                    if old and old.updated == updated:
                        continue
                    first_seen = reader.get_tag((source["url"], link), "radar.first_seen", None) if old else None
                    first_seen = first_seen or (old.added.isoformat() if old else utcnow().isoformat())
                    reader.add_entry({"feed_url": source["url"], "id": link, "link": link,
                                      "title": item["title"], "published": parse_time(item["created_at"]),
                                      "updated": updated, "summary": (item.get("body") or "")[:30000]}, overwrite=bool(old))
                    reader.set_tag((source["url"], link), "radar.first_seen", first_seen)
                    merged = item.get("pull_request", {}).get("merged_at")
                    stage = "提案已合并" if merged else "提案已关闭（未合并）" if item["state"] == "closed" else "提案讨论"
                    reader.set_tag((source["url"], link), "radar.stage", stage)
                    new += old is None
                    modified += old is not None
                if len(payload["items"]) < 100:
                    break
        return new, modified

    def collect(self, due_only=False):
        with collection_lock(self.data_dir / "collect.lock") as acquired:
            if not acquired:
                return {"status": "busy", "message": "已有采集任务正在运行"}
            if due_only and utcnow() < self.next_run():
                return {'status': 'skipped', 'message': '当天任务已执行或尚未到期',
                        'next_run': self.next_run().isoformat()}
            self.running.set()
            started = clock.monotonic()
            run = {"started": utcnow().isoformat(), "finished": None, "status": "running",
                   "new": 0, "modified": 0, "ok": 0, "failed": 0, "errors": [],
                   "phase": "rankings", "current_source": "", "timings": {},
                   "total_sources": sum(self.collectible(s) for s in self.sources)}
            self.save_run(run)
            try:
                if self.ranking_history:
                    try:
                        run['rankings'] = self.ranking_history.evaluate_due(parse_time(run['started']))
                    except Exception:
                        LOG.exception('到期榜单未完成，继续每日采集')
                        run['rankings'] = {'status': 'error', 'processed': 0}
                    run['timings']['rankings'] = round(clock.monotonic() - started, 2)
                phase_started = clock.monotonic()
                run.update(phase='collect', current_source='RSS 与项目订阅')
                self.save_run(run)
                with self.reader() as reader:
                    from .papers import discover_editions
                    run['discovered_editions'] = discover_editions(self, reader)
                    run['total_sources'] = sum(self.collectible(s) for s in self.sources)
                    for result in reader.update_feeds_iter(scheduled=False, workers=6):
                        source = self.by_url[result.url]
                        if isinstance(result.value, UpdateError):
                            error = str(result.value)
                            self.set_health(reader, source, error=error)
                            run["failed"] += 1
                            run["errors"].append({"source": source["name"], "error": error})
                        else:
                            new = result.value.new if result.value else 0
                            modified = result.value.modified if result.value else 0
                            self.set_health(reader, source, new=new, modified=modified)
                            run["ok"] += 1
                            run["new"] += new
                            run["modified"] += modified
                        self.save_run(run, throttle=0.5)
                    for source in self.sources:
                        if source["kind"] not in ("web", "github_search", "conference", "journal", "arxiv") or not self.collectible(source):
                            continue
                        run['current_source'] = source['name']
                        self.save_run(run, throttle=0.5)
                        source_started = clock.monotonic()
                        try:
                            def progress(message):
                                run['current_source'] = source['name'] + ' · ' + message
                                self.save_run(run, throttle=0.5)
                            warning = None
                            if source['kind'] == 'web':
                                from .vendor_sources import collect_vendor
                                new, modified = collect_vendor(reader, source)
                            elif source['kind'] == 'conference':
                                from .papers import check_conference, collect_conference
                                new, modified, warning = (check_conference(reader, source, self.zone, progress=progress)
                                    if self.config.get('paper_library') else collect_conference(reader, source, progress=progress))
                            elif source['kind'] == 'journal':
                                from .papers import check_journal, collect_journal
                                journal = check_journal if self.config.get('paper_library') else collect_journal
                                profile = self.personalizer.load()['profile'] if source.get('prioritize_profile') else None
                                new, modified, warning = journal(reader, source, progress=progress, profile=profile)
                            elif source['kind'] == 'arxiv':
                                if self.config.get('paper_library'):
                                    from .arxiv import collect_arxiv
                                    new, modified, warning = collect_arxiv(reader, source, self.zone, progress)
                                else:
                                    wait_for_arxiv()
                                    result = reader.update_feed(source['url'])
                                    new, modified = (result.new, result.modified) if result else (0, 0)
                            else:
                                new, modified = self.collect_github(reader, source)
                            self.set_health(reader, source, new=new, modified=modified, warning=warning,
                                            seconds=round(clock.monotonic() - source_started, 2))
                            run["ok"] += 1
                            run["new"] += new
                            run["modified"] += modified
                        except (requests.RequestException, ValueError, KeyError, RuntimeError, UpdateError) as error:
                            self.set_health(reader, source, error=str(error),
                                            seconds=round(clock.monotonic() - source_started, 2))
                            run["failed"] += 1
                            run["errors"].append({"source": source["name"], "error": str(error)})
                        self.save_run(run)
                # Run independent sub-collectors concurrently (each owns disjoint storage/locks).
                sub_tasks = []
                if self.events is not None:
                    sub_tasks.append(('events', '北京线下活动', lambda: self.events.collect(inside_collection=True)))
                if self.demands is not None:
                    sub_tasks.append(('demands', '需求发现', lambda: self.demands.collect(inside_collection=True, run_brief=False)))
                if self.cloud_conferences is not None:
                    sub_tasks.append(('cloud_conferences', '云原生会议', lambda: self.cloud_conferences.refresh(automatic=True)))
                if sub_tasks:
                    from concurrent.futures import ThreadPoolExecutor
                    run['current_source'] = ' / '.join(label for _, label, _ in sub_tasks)
                    self.save_run(run)
                    def _run_sub(item):
                        key, label, fn = item
                        try:
                            return key, fn()
                        except Exception:
                            LOG.exception('%s采集失败，继续其他任务', label)
                            return key, {'status': 'error'}
                    with ThreadPoolExecutor(max_workers=len(sub_tasks)) as pool:
                        for key, res in pool.map(_run_sub, sub_tasks):
                            run[key] = res
                from .materials import export_sources
                run['material_archive'] = export_sources(self)
                run['timings']['collect'] = round(clock.monotonic() - phase_started, 2)
                run.update(phase='evaluate', current_source='')
                self.save_run(run)
                phase_started = clock.monotonic()
                collection_issues = any(run.get(key, {}).get('status') in ('error', 'partial', 'busy')
                                        for key in ('events', 'demands', 'cloud_conferences'))
                run["status"] = "partial" if run["failed"] or collection_issues else "ok"
                if run["ok"] == 0:
                    run["status"] = "error"
                try:
                    run["personalization"] = self.personalizer.run(automatic=True, days=30, refresh_rankings=False)
                except Exception:
                    LOG.exception("画像筛选未完成，保留采集记录与规则结果")
                    run["personalization"] = {"status": "error", "processed": 0}
                if self.config.get('paper_library'):
                    from .paper_library import PAPER_PERIODS
                    run['paper_batches'] = []
                    for kind, period in [('conferences', 'week'), *(('papers', p) for p in PAPER_PERIODS)]:
                        report = {'kind': kind, 'period': period, 'processed': 0}
                        try:
                            batch = self.paper_library.capture(kind, period, reuse_unchanged=kind == 'papers')
                            report.update(id=batch['id'], status=batch['status'])
                            if batch['status'] in ('ready', 'budget', 'error', 'disabled', 'missing_key', 'busy', 'day_changed'):
                                report.update(self.personalizer.run(automatic=True, library_batch=batch['id']))
                            elif batch['status'] == 'waiting':
                                assessment = self.paper_library.evaluate_available(batch, automatic=True)
                                report.update(processed=assessment['processed'], assessment_status=assessment['status'])
                                if assessment['status'] not in ('ok', 'disabled'):
                                    report['status'] = assessment['status']
                        except Exception:
                            LOG.exception('论文批次处理失败，继续其他批次')
                            report.update(status='error')
                        run['paper_batches'].append(report)
                if self.demands is not None and self.demands.config.get('brief_automatic', False):
                    try:
                        brief_result = self.demands.brief.run(automatic=True)
                    except Exception:
                        LOG.exception('需求中文整理失败，继续其他评估')
                        brief_result = {'status': 'error'}
                    if isinstance(run.get('demands'), dict):
                        run['demands']['brief'] = brief_result
                outcomes = [run.get('rankings', {}), run['personalization'], *run.get('paper_batches', []),
                            run.get('demands', {}).get('brief', {})]
                if self.cloud_conferences is not None:
                    try:
                        run['cloud_conference_ranking'] = self.cloud_conferences.rank(True, None)
                    except Exception:
                        LOG.exception('云原生会议排序失败')
                        run['cloud_conference_ranking'] = {'status': 'error'}
                    outcomes.append(run['cloud_conference_ranking'])
                has_warnings = (run.get('rankings', {}).get('status') == 'waiting' or
                                any(r.get('status') in ('error', 'budget', 'missing_key', 'day_changed', 'busy') for r in outcomes))
                if run['status'] == 'ok' and has_warnings:
                    run['status'] = 'partial'
                run['timings']['evaluate'] = round(clock.monotonic() - phase_started, 2)
                run['phase'] = 'export'
                self.save_run(run)
                phase_started = clock.monotonic()
                if self.ranking_history:
                    self.ranking_history.refresh()
                self.export_digest()
                self.export_collection_notices()
                run['timings']['export'] = round(clock.monotonic() - phase_started, 2)
            except Exception as error:
                run["status"] = "error"
                run["errors"].append({"source": "采集任务", "error": str(error)})
                LOG.exception("采集任务失败")
            finally:
                run["finished"] = utcnow().isoformat()
                run['phase'] = 'done'
                run['timings']['total'] = round(clock.monotonic() - started, 2)
                self.save_run(run)
                self.running.clear()
            return run

    def collectible(self, source):
        if source['kind'] == 'watch' or source.get('enabled', True) is False:
            return False
        if self.config.get('paper_library') and source['kind'] == 'conference':
            today = utcnow().astimezone(self.zone).date()
            return source['year'] == today.year and source['id'] not in self.paper_library.completed_conferences(today.year)
        return True

    def is_collecting(self):
        if self.running.is_set():
            return True
        with collection_lock(self.data_dir / 'collect.lock') as acquired:
            return not acquired

    def start_collection(self, due_only=False):
        with self._start_lock:
            if self.is_collecting() or self.personalizer.running.is_set() or self.paper_library.running.is_set() or (self.ranking_history and self.ranking_history.running.is_set()):
                return False
            self.running.set()
            def work():
                try:
                    self.collect(due_only=due_only)
                finally:
                    self.running.clear()
            threading.Thread(target=work, name="radar-collector", daemon=True).start()
            return True

    def schedule(self, stop):
        while not stop.is_set():
            if not self.running.is_set() and utcnow() >= self.next_run():
                self.start_collection(due_only=True)
            stop.wait(30)

    def source_health(self):
        from .entry_cache import database_stamp
        year = utcnow().astimezone(self.zone).year
        archived = self.paper_library.completed_conferences(year)
        cache_key = (database_stamp(self.database), year, tuple(sorted(archived)), len(self.sources))
        cached = getattr(self, '_health_cache', None)
        if cached is not None and cached[0] == cache_key:
            return [dict(r) for r in cached[1]]
        with self.reader() as reader:
            results = []
            for source in self.sources:
                health = reader.get_tag(source["url"], "radar.health", {}) if source["kind"] != "watch" else {}
                monitor = reader.get_tag(source['url'], 'radar.monitor', {}) if source['kind'] != 'watch' else {}
                row = {**source, **health, 'monitor': monitor}
                from .materials import folder_parts
                row['materials_folder'] = str(self.materials_root / folder_parts(
                    source, source.get('year') or year))
                if source['id'] in archived:
                    row.update(archived=True, error=None, warning=None,
                               monitor={'status': 'archived', 'message': '标题与摘要已补齐并归档；不再检索该届会议。'})
                results.append(row)
            self._health_cache = (cache_key, results)
            return [dict(r) for r in results]

    def export_collection_notices(self):
        lines = ['# 采集更新与待手动补充', '', f'更新于 {utcnow().astimezone(self.zone):%Y-%m-%d %H:%M}', '']
        for source in self.source_health():
            if (source['kind'] not in ('conference', 'journal') or source.get('archived') or
                    source.get('enabled', True) is False or
                    source['kind'] == 'conference' and source['year'] != utcnow().astimezone(self.zone).year):
                continue
            lines += [f"## {source['name']}", '', source['url'], '', source['monitor'].get('message', '等待检查'),
                      source.get('error') or '', source.get('warning') or '', '']
        from .paper_library import PAPER_PERIODS
        for kind, period in [('conferences', 'year'), *(('papers', p) for p in PAPER_PERIODS)]:
            batch = self.paper_library.latest(kind, period, utcnow().astimezone(self.zone).year)
            if batch:
                lines += [self.paper_library.export(batch['id'], missing=True), '']
        atomic_text(self.data_dir / 'collection-notices.md', '\n'.join(lines))

    def entries(self, stale_ok=False):
        return self.entry_cache.get(stale_ok=stale_ok)

    def warmup(self):
        try:
            self.entries()
            if self.demands is not None:
                self.demands.view(include_items=True)
        except Exception:
            LOG.exception('后台缓存预热失败，下次读取时重试')

    def entry_record(self, entry, source, tags):
        link = safe_url(entry.link)
        if not link:
            return None
        summary = plain(entry.summary or (entry.content[0].value if entry.content else ""))
        title = plain(entry.title) or "无标题"
        is_pr = source["kind"] == "github_search"
        published, updated = entry.published, entry.updated
        event_time = updated if is_pr else published or updated
        url_date = (url_path_date(link, self.zone)
                    if not is_pr and event_time is None and source["category"] != "论文" else None)
        if url_date is not None:
            event_time = url_date
        first_seen = parse_time(tags.get("radar.first_seen")) or entry.added
        stage = tags.get("radar.stage") or source.get("stage", "技术文章")
        paper = tags.get('radar.paper', {})
        publication_date = published if source['category'] == '论文' and source['kind'] not in ('arxiv', 'rss') else None
        publication_label = '正式发表日期'
        date_label = ("讨论更新时间" if is_pr else "发布时间" if published else "来源更新时间" if updated
                      else "发布时间（URL 路径日期）" if url_date else "收录时间（无精确公开日）" if paper.get('year') else "发现时间（原文未标注日期）")
        if source['kind'] == 'conference':
            if published:
                date_label = '正式发表日期'
            preprints = [d for d in paper.get('dates', []) if d['kind'] == 'preprint' and d['precision'] == 'day']
            if preprints:
                earliest = min(parse_time(d['value'] + 'T00:00:00+00:00') for d in preprints)
                if event_time is None or earliest < event_time:
                    event_time, date_label = earliest, '预印本首次公开日期'
            public = [parse_time(d['value'] + 'T00:00:00+00:00') for d in paper.get('dates', [])
                      if d['kind'] == 'proceedings_public' and d['precision'] == 'day']
            if public:
                if publication_date is None:
                    publication_date, publication_label = min(public), '论文集公开日期'
                if event_time is None or min(public) < event_time:
                    event_time, date_label = min(public), '论文集公开日期'
        if source["category"] == "版本" and re.search(r"(?<![a-z])(?:alpha|beta|preview|nightly|dev|pre|rc)[.-]?\d*(?![a-z])", title, re.I):
            stage = "预发布版本"
        relevance = classify(title, summary, source)
        if stage == "预发布版本":
            relevance["score"] -= 6
        return {"id": entry.id, "feed_url": entry.feed_url, "url": link,
                        "title": title, "summary": summary[:650], "source": source["name"],
                        "author": "、".join(author.name for author in entry.authors if author.name),
                        "author_keys": {title_key(author.name) for author in entry.authors if author.name},
                        "summary_source": paper.get('abstract_source') or source['name'],
                        "summary_url": paper.get('abstract_url') or link,
                        "publication_date": publication_date, "publication_label": publication_label,
                        "paper": paper, "list_entry": bool(tags.get('radar.list_entry')),
                        "paper_dates": [{**d, 'label': PAPER_DATE_LABELS[d['kind']]} for d in paper.get('dates', []) if d['kind'] in PAPER_DATE_LABELS],
                        "paper_versions": [{"source": source['name'], 'venue': paper.get('venue', ''),
                            'year': paper.get('year'), 'stage': stage, 'url': link}] if source['category'] == '论文' else [],
                        "source_id": source["id"], "category": source["category"],
                        "model_family": source.get("model_family", ""),
                        "model_only": source.get("model_only", False),
                        "model_repository": source.get("parser") == "model-repositories",
                        "ecosystems": [source["ecosystem"]] if source.get("ecosystem") else [],
                        "project": source.get("project", source["id"].removesuffix("-blog")),
                        "sources": [source["name"]], "refs": [(entry.feed_url, entry.id)],
                        "stage": stage,
                        "published": published, "updated": updated, "first_seen": first_seen,
                        "date": event_time or first_seen, "undated": event_time is None,
                        "date_label": date_label,
                        "read": entry.read, "read_modified": entry.read_modified,
                        "important": entry.important is True,
                        **relevance}

    def deduplicate(self, records):
        records.sort(key=lambda x: (bool(x['paper'].get('venue')), x["score"], x["date"]), reverse=True)
        unique, by_url, by_title = [], {}, {}
        for item in records:
            url_key = canonical_url(item["url"])
            if item['paper'].get('doi'):
                url_key = 'doi:' + item['paper']['doi']
            elif item['paper'].get('list_entry') or item.get('list_entry'):
                url_key += '#' + item['id']
            key = title_key(item["title"])
            title_identity = key if len(key) >= 20 and item["category"] != "版本" else ""
            duplicate = by_url.get(url_key)
            if duplicate is None and title_identity:
                for candidate in by_title.get(title_identity, []):
                    same_paper = candidate['category'] == item['category'] == '论文' and bool(candidate['author_keys'] & item['author_keys'])
                    if candidate["source_id"] != item["source_id"] and (same_paper or
                            (candidate['category'] != '论文' and abs(candidate["date"] - item["date"]) < timedelta(days=3))):
                        duplicate = candidate
                        break
            if duplicate is None:
                unique.append(item)
                duplicate = item
            else:
                duplicate["sources"] = list(dict.fromkeys(duplicate["sources"] + item["sources"]))
                duplicate["model_family"] = duplicate["model_family"] or item["model_family"]
                duplicate["model_only"] &= item["model_only"]
                duplicate["ecosystems"] = list(dict.fromkeys(duplicate["ecosystems"] + item["ecosystems"]))
                duplicate["refs"].extend(item["refs"])
                duplicate['paper_versions'].extend(item['paper_versions'])
                for evidence in item['paper_dates']:
                    if evidence not in duplicate['paper_dates']:
                        duplicate['paper_dates'].append(evidence)
                if item["read"]:
                    if not duplicate["read"]:
                        duplicate["read_modified"] = item.get("read_modified")
                    elif item.get("read_modified") and (
                        not duplicate.get("read_modified") or item["read_modified"] > duplicate["read_modified"]
                    ):
                        duplicate["read_modified"] = item["read_modified"]
                duplicate["read"] |= item["read"]
                duplicate["important"] |= item["important"]
                duplicate["first_seen"] = min(duplicate["first_seen"], item["first_seen"])
                if duplicate['category'] == item['category'] == '论文' and len(item['summary']) > len(duplicate['summary']):
                    duplicate.update(summary=item['summary'], summary_source=item['summary_source'], summary_url=item['summary_url'])
                if item.get('publication_date') and (not duplicate.get('publication_date') or item['publication_date'] > duplicate['publication_date']):
                    duplicate.update(publication_date=item['publication_date'], publication_label=item['publication_label'])
                if duplicate['category'] == item['category'] == '论文' and not item['undated']:
                    if duplicate['undated'] or item['date'] < duplicate['date']:
                        duplicate.update(date=item['date'], undated=False, date_label='论文首次公开时间（已知版本中最早）')
            by_url[url_key] = duplicate
            if title_identity:
                candidates = by_title.setdefault(title_identity, [])
                if not any(candidate is duplicate for candidate in candidates):
                    candidates.append(duplicate)
        return unique

    def select(self, entries, day=None, days=1, ecosystem="", paper=None, paper_scope='first'):
        from .ranking import research_ranking, ranking_time
        day = day or utcnow().astimezone(self.zone).date()
        start = datetime.combine(day - timedelta(days=days - 1), time.min, self.zone)
        end = datetime.combine(day + timedelta(days=1), time.min, self.zone)
        now = utcnow()
        candidates = [e for e in entries if (stamp := ranking_time(e, paper_scope)[0]) is not None and start <= stamp < end and stamp <= now
                      and (not ecosystem or ecosystem in e["ecosystems"])
                      and (paper is None or (e['category'] == '论文') == paper)]
        return research_ranking(candidates, min(now, end - timedelta(microseconds=1)), paper_scope=paper_scope)

    def digest(self, day=None, days=7, ecosystem="", paper_scope='first'):
        from .ranking import BOARDS, PAPER_SCOPES
        from .model_news import model_markdown
        if self.ranking_history:
            now = utcnow()
            options = self.ranking_history.options(days, now)
            edition = next((e for e in options if e['start'].date() <= day < e['end'].date()), None) if day else options[0]
            if not edition:
                raise ValueError('该期榜单不在允许回看的范围内')
            entries = self.entries()
            data = self.ranking_history.view(edition, entries, now, ecosystem, paper_scope)
            models = self.ranking_history.model_view(edition, entries, now, ecosystem, self.source_health())
            return self.ranking_history.export(edition, data, ecosystem, paper_scope, models)
        day = day or utcnow().astimezone(self.zone).date()
        entries = self.entries()
        period = {1: "今日研究热榜", 7: "研究热榜 · 周榜", 30: "研究热榜 · 月榜"}[days]
        lines = [f"# CNCF & AI Infra {period} · {day.isoformat()}", "",
                 f"时区：{self.zone.key}；生成于 {utcnow().astimezone(self.zone):%Y-%m-%d %H:%M}。", "",
                 f"统计范围：{day - timedelta(days=days - 1):%Y-%m-%d} 至 {day:%Y-%m-%d}，最近 {days} 个自然日，含结束日。", "",
                 f"生态范围：{ecosystem or '全部生态'}。", "",
                 f"论文时间口径：{PAPER_SCOPES[paper_scope]}；近期收录不表示近期发表。", "",
                 "论文按上述口径筛选；其他资讯按发布时间、提案按讨论更新时间筛选。近期收录的旧论文不代表新成果。", "",
                 ("本简报包含技术与开源动态榜及模型动态榜；年度会议论文和 arXiv/期刊论文在对应页面导出。"
                  if self.config.get('paper_library') else "与网页热榜使用同一排名：论文与技术及开源动态分别排名，各按当前画像的 AI 相关度降序，同分按日期排序，每榜最多 10 条。"), "",
                 ("技术动态按标题与短摘录评估；论文使用完整摘要评估，已评分的论文进入对应榜单。"
                  if self.config.get('paper_library') else "未评估、证据不足、建议略过或相关度低于 50 的内容暂不上榜。AI 只读标题和短摘录，不代表全文审阅。"), "",
                 "摘要为原文摘录，研究提示为关键词规则生成，请以原文为准。", ""]
        for board in BOARDS:
            if self.config.get('paper_library') and board['paper']:
                lines += ['## 论文独立页面', '', '年度会议论文：/conferences；arXiv 与期刊论文：/papers。', '',
                          '论文评分可在对应页面查看和导出，目录覆盖情况见采集状态。', '']
                continue
            selected = self.select(entries, day, days, ecosystem, paper=board['paper'], paper_scope=paper_scope)
            lines += [f"## {board['title']}", "", board['description'], ""]
            if not selected:
                lines += ["本榜在当前范围内暂无符合条件的 AI 排名。请更新 AI 排名、配置模型或扩大时间范围；原始资讯可在按需查看中阅读。", ""]
            for i, item in enumerate(selected, 1):
                title = re.sub(r"([\\`*{}\[\]<>#])", r"\\\1", item["title"])
                excerpt = re.sub(r"([\\`*{}\[\]<>#])", r"\\\1", item["summary"][:450])
                lines += [f"### {i}. [{title}](<{item['url']}>)", "",
                          f"来源：{'、'.join(item['sources'])} · {item['stage']} · {' / '.join(item['topics'])}", "",
                          f"{item['date_label']}：{item['date'].astimezone(self.zone):%Y-%m-%d %H:%M}；首次发现：{item['first_seen'].astimezone(self.zone):%Y-%m-%d %H:%M}。", "",
                          f"本榜时间口径：{item['ranking_date_label']} {item['ranking_date'].astimezone(self.zone):%Y-%m-%d %H:%M}。", "",
                          f"原文摘录：{excerpt or '源未提供摘要，请阅读原文。'}", "", item["reason"], ""]
                if item['paper_versions']:
                    for evidence in item['paper_dates']:
                        lines += [f"{evidence['label']}：{evidence['value']}（精度：{evidence['precision']}；来源：{evidence['source_url']}）。", ""]
                    lines += ["论文版本：" + '；'.join(f"{v['source']}（{v['stage']}）" for v in item['paper_versions']) +
                              f"。摘录来自 {item['summary_source']}。", ""]
                if item.get("ai"):
                    result = item["ai"]
                    escape = lambda s: re.sub(r"([\\`*{}\[\]<>#])", r"\\\1", s)
                    lines += [f"AI 中文要点：{escape(result['summary'])}", "",
                              f"与画像的联系：{escape(result['reason'])}；相关度 {result['score']}/100；证据把握 {result['confidence']}。", "",
                              f"建议核验：{escape(result['next_step'])}", ""]
        start = datetime.combine(day - timedelta(days=days - 1), time.min, self.zone)
        end = datetime.combine(day + timedelta(days=1), time.min, self.zone)
        now = utcnow()
        lines += model_markdown((e for e in entries if start <= e['date'] < end and e['date'] <= now and
                                 (not ecosystem or ecosystem in e['ecosystems'])), self.zone)
        errors = [s for s in self.source_health() if s.get("error") and s.get("enabled", True)]
        if errors:
            lines += ["## 采集完整性", "", "以下来源最近一次采集失败，简报可能缺少其最新内容：", ""]
            lines += [f"- {s['name']}：{plain(s['error'])}" for s in errors]
            lines.append("")
        return "\n".join(lines)

    def export_digest(self, day=None, days=7, paper_scope='first'):
        day = day or utcnow().astimezone(self.zone).date()
        suffix = "" if days == 1 else f"-{days}d"
        if paper_scope != 'first':
            suffix += '-' + paper_scope
        path = self.data_dir / "digests" / f"{day.isoformat()}{suffix}.md"
        atomic_text(path, self.digest(day, days, paper_scope=paper_scope))
        return path

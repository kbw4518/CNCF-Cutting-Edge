from datetime import timedelta
from copy import deepcopy
import json
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from radar.papers import check_conference, check_journal, collect_conference, discover_editions
from radar.web import create_app
from radar.core import collection_lock
from test_paper_library import conference, journal
from test_paper_dates import ROW
from test_radar import NOW, RadarFixture, source


def programme(extra=''):
    return BeautifulSoup('''<h1>OSDI 2026</h1><article class="node-paper">
        <h2><a href="/presentation/one">GPU resource isolation</a></h2>
        <div class="field-name-field-paper-description-long">A complete systems abstract.</div>
        </article>''' + extra, 'html.parser')


class CollectionMonitoringTest(RadarFixture):
    def configure(self, sources):
        self.radar = self.make_radar(sources)
        self.radar.config['paper_library'] = True

    def test_archived_conference_skips_network_and_preserves_published_batch(self):
        self.configure([conference()])
        self.add('one')
        lib = self.radar.paper_library
        with self.radar.reader() as reader:
            reader.set_tag(self.radar.sources[0]['url'], 'radar.catalogue', {'complete': True, 'expected': 1, 'ids': ['one']})
        batch = lib.capture('conferences')
        with lib.db() as db:
            db.execute("UPDATE batches SET status='published',published_at=? WHERE id=?", (NOW.isoformat(), batch['id']))
        with self.radar.reader() as reader:
            self.radar.set_health(reader, self.radar.sources[0], error='Old timeout')
        self.assertFalse(self.radar.collectible(self.radar.sources[0]))
        health = self.radar.source_health()[0]
        self.assertTrue(health['archived'])
        self.assertIsNone(health['error'])
        with patch('radar.papers.page') as fetch, patch('radar.personalization.requests.post') as model:
            self.assertEqual(lib.capture('conferences')['id'], batch['id'])
            lib.perform('collect', 'conferences', 'week', 2026)
            fetch.assert_not_called()
            model.assert_not_called()
        self.assertIn('已归档 1', create_app(self.radar).test_client().get('/sources?group=conference').get_data(as_text=True))

    def test_changed_conference_programme_is_collected_once(self):
        self.configure([conference()])
        s = self.radar.sources[0]
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=programme()), \
                patch('radar.papers.collect_conference', wraps=collect_conference) as collect:
            self.assertEqual(check_conference(reader, s, self.radar.zone)[0], 1)
            self.assertEqual(check_conference(reader, s, self.radar.zone)[:2], (0, 0))
            self.assertEqual(collect.call_count, 1)
            state = reader.get_tag(s['url'], 'radar.monitor')
            self.assertEqual(state['status'], 'collected')
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=programme('''
                <article class="node-paper"><h2><a href="/presentation/two">New inference system</a></h2>
                <div class="field-name-field-paper-description-long">Second full abstract.</div></article>''')):
            self.assertEqual(check_conference(reader, s, self.radar.zone)[0], 1)
            self.assertEqual(len(list(reader.get_entries())), 2)

    def test_announced_papers_are_not_ingested_before_conference_ends(self):
        self.configure([conference(event_end=(NOW + timedelta(days=1)).date().isoformat())])
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=programme()), \
                patch('radar.papers.collect_conference') as collect:
            self.assertEqual(check_conference(reader, self.radar.sources[0], self.radar.zone), (0, 0, None))
            collect.assert_not_called()
            state = reader.get_tag(self.radar.sources[0]['url'], 'radar.monitor')
            self.assertEqual(state['status'], 'announced')
            self.assertEqual(state['papers'], 1)

    def test_journal_existing_issue_only_checks_incremental_metadata(self):
        self.configure([journal()])
        s = self.radar.sources[0]
        self.add('old')
        payload = {'items': [{'volume': '37', 'issue': '11', 'published-print': {'date-parts': [[2026, 11]]}}]}
        with self.radar.reader() as reader:
            reader.set_tag((s['url'], 'old'), 'radar.paper', {'volume': '37', 'issue': '11'})
            reader.set_tag(s['url'], 'radar.monitor', {'issue': ['37', '11'], 'indexed_through': NOW.isoformat()})
            with patch('radar.paper_dates.get_json', side_effect=[payload, {'items': []}] * 2) as probe, \
                    patch('radar.papers.enrich_abstracts') as enrich:
                for _ in range(2):
                    self.assertEqual(check_journal(reader, s), (0, 0, None))
                self.assertEqual(probe.call_count, 4)
                self.assertIn('from-index-date:2026-11-01', probe.call_args.args[1]['filter'])
                enrich.assert_not_called()
            self.assertEqual(reader.get_tag(s['url'], 'radar.monitor')['issue'], ['37', '11'])

    def test_new_journal_issue_enriches_once_and_records_manual_gap(self):
        self.configure([journal()])
        s = self.radar.sources[0]
        payload = {'items': [
            {'volume': '37', 'issue': '11', 'published-print': {'date-parts': [[2026, 11]]}},
            {'volume': '38', 'issue': '1', 'published-print': {'date-parts': [[2027, 1]]}},
            {'volume': '37', 'issue': '12', 'published-print': {'date-parts': []}}]}
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value=payload), \
                patch('radar.papers.collect_journal', side_effect=[(2, 0, '1 篇缺摘要'), (0, 0, None)]) as collect:
            self.assertEqual(check_journal(reader, s)[0], 2)
            self.assertEqual(check_journal(reader, s)[:2], (0, 0))
            self.assertNotIn('indexed_since', collect.call_args_list[0].kwargs)
            self.assertEqual(collect.call_args.kwargs['issue'], ['37', '11'])
            self.assertEqual(collect.call_args.kwargs['indexed_since'], '2026-11-01')
            state = reader.get_tag(s['url'], 'radar.monitor')
            self.assertEqual(state['status'], 'unchanged')
            self.assertIn('未发现新一期', state['message'])
            self.assertIn('1 篇缺摘要', state['warning'])

    def test_late_papers_in_same_issue_are_imported_and_unchanged_batches_are_reused(self):
        self.configure([journal()])
        url = self.radar.sources[0]['url']
        first, late, new_issue = (deepcopy(ROW) for _ in range(3))
        for row, issue, slug in [(first, '9', 'published'), (late, '9', 'late'), (new_issue, '10', 'next')]:
            row.update(volume='37', issue=issue, DOI=f'10.1145/{slug}.123', title=[f'GPU scheduling {slug}'],
                       abstract='Published abstract', published={'date-parts': [[2026, 11, 1]]},
                       **{'published-print': {'date-parts': [[2026, 11, 1]]}})
        pages = [[first], [first], [first], [late], [first], [], [first, new_issue], [new_issue]]
        capture = lambda: self.radar.paper_library.capture('papers', 'journals', reuse_unchanged=True)
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json',
                                                 side_effect=[{'items': rows} for rows in pages]):
            self.assertEqual(check_journal(reader, self.radar.sources[0])[:2], (1, 0))
            before = capture()
            self.assertEqual(check_journal(reader, self.radar.sources[0])[:2], (1, 0))
            after = capture()
            self.assertNotEqual(after['id'], before['id'])
            self.assertEqual(len(after['papers']), 2)
            self.assertIn('有增补', reader.get_tag(url, 'radar.monitor')['message'])
            self.assertEqual(check_journal(reader, self.radar.sources[0])[:2], (0, 0))
            self.assertEqual(capture()['id'], after['id'])
            folder = self.radar.materials_root / after['groups'][0]['folder']
            (folder / 'papers.md').write_text('# GPU scheduling late\n\n## 摘要\nA fuller verified abstract.', encoding='utf-8')
            supplemented = capture()
            self.assertNotEqual(supplemented['id'], after['id'])
            self.assertIn('A fuller verified abstract.', {paper['summary'] for paper in supplemented['papers']})
            self.assertEqual(check_journal(reader, self.radar.sources[0])[:2], (1, 0))
            newest = capture()
            self.assertEqual(newest['groups'][0]['issue'], '10')
            self.assertEqual(len(newest['papers']), 1)
            self.assertEqual(len(list(reader.get_entries(feed=url))), 3)

    def test_unknown_journal_issue_is_not_reported_as_no_updates(self):
        self.configure([journal()])
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value={'items': []}), \
                patch('radar.papers.collect_journal') as collect:
            warning = check_journal(reader, self.radar.sources[0])[2]
            self.assertIn('无法确认是否更新', warning)
            collect.assert_not_called()

    def test_journal_failed_new_issue_is_retried_without_advancing_marker(self):
        self.configure([journal()])
        payload = {'items': [{'volume': '37', 'issue': '11', 'published-print': {'date-parts': [[2026, 11]]}}]}
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value=payload), \
                patch('radar.papers.collect_journal', side_effect=ValueError('incomplete')) as collect:
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, 'incomplete'):
                    check_journal(reader, self.radar.sources[0])
            self.assertEqual(collect.call_count, 2)
            self.assertFalse(reader.get_tag(self.radar.sources[0]['url'], 'radar.monitor', {}).get('issue'))

    def test_only_new_issue_abstracts_are_enriched(self):
        from radar.papers import collect_journal
        self.configure([journal()])
        old, new, related = (deepcopy(ROW) for _ in range(3))
        old.update(volume='37', issue='10')
        new.update(volume='37', issue='11', DOI='10.1145/new.123')
        related.update(volume='37', issue='11', DOI='10.1145/new.124', title=['Durable execution for agent sandboxes'])
        profile = {'topics': ['Agent 长任务与故障恢复'], 'keywords': 'durable execution', 'avoid': ''}
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value={'items': [old, new, related]}), \
                patch('radar.papers.enrich_abstracts', return_value=[]) as enrich:
            self.assertEqual(collect_journal(reader, self.radar.sources[0], issue=['37', '11'], profile=profile)[0], 2)
            self.assertEqual([r['paper']['doi'] for r in enrich.call_args.args[1]], ['10.1145/new.124', '10.1145/new.123'])

    def test_daily_paper_snapshots_preserve_unchanged_issue_confirmation(self):
        self.configure([journal()])
        self.add('paper')
        with self.radar.reader() as reader:
            reader.set_tag((self.radar.sources[0]['url'], 'paper'), 'radar.paper', {
                'volume': '37', 'issue': '11', 'journal': True,
                'dates': [{'kind': 'published_print', 'value': '2026-11', 'precision': 'month'}]})
        lib = self.radar.paper_library
        batch = lib.capture('papers')
        checked = lib.confirm(batch['id'], 'tpds', 1, 'Official journal issue checked')
        fresh = lib.capture('papers', force=True)
        self.assertNotEqual(fresh['id'], checked['id'])
        self.assertTrue(fresh['groups'][0]['confirmed'])
        self.assertEqual(fresh['status'], 'ready')

    def test_checklist_export_and_daily_schedule(self):
        self.configure([journal()])
        self.radar.config['interval_minutes'] = 1440
        self.radar.save_run({'started': NOW.isoformat(), 'finished': NOW.isoformat(), 'status': 'ok'})
        self.assertEqual(self.radar.next_run(), NOW + timedelta(days=1))
        with self.radar.reader() as reader:
            reader.set_tag(self.radar.sources[0]['url'], 'radar.monitor', {
                'status': 'unknown', 'message': '请手动核对期刊目录'})
        self.radar.export_collection_notices()
        response = create_app(self.radar).test_client().get('/collection-notices.md')
        self.assertEqual(response.status_code, 200)
        self.assertIn('请手动核对期刊目录', response.get_data(as_text=True))
        self.assertIn('attachment;', response.headers['Content-Disposition'])

    def test_fixed_morning_schedule_avoids_drift_and_duplicate_daily_runs(self):
        self.radar.config['daily_at'] = '09:00'
        due = NOW.replace(hour=1)
        self.assertEqual(self.radar.next_run(), due)
        self.radar.save_run({'started': NOW.isoformat(), 'finished': NOW.isoformat(), 'status': 'ok'})
        self.assertEqual(self.radar.next_run(), due + timedelta(days=1))
        with patch.object(self.radar.personalizer, 'run') as ai:
            self.assertEqual(self.radar.collect(due_only=True)['status'], 'skipped')
            ai.assert_not_called()
        self.radar.save_run({'started': (NOW - timedelta(days=1)).isoformat(), 'status':'ok'})
        with patch('radar.core.utcnow', return_value=NOW.replace(hour=0)):
            self.assertEqual(self.radar.next_run(), due)
        self.radar.save_run({'started': NOW.isoformat(), 'status': 'running', 'finished': None})
        self.assertEqual(self.radar.next_run(), NOW)

    def test_an_external_daily_job_is_visible_and_blocks_overlapping_actions(self):
        self.radar.save_run({'started': NOW.isoformat(), 'status': 'running', 'phase': 'collect'})
        with collection_lock(self.radar.data_dir / 'collect.lock') as acquired:
            self.assertTrue(acquired)
            self.assertTrue(self.radar.is_collecting())
            status = create_app(self.radar).test_client().get('/api/status').get_json()
            self.assertTrue(status['running'])
            self.assertFalse(self.radar.start_collection())
            self.assertFalse(self.radar.personalizer.start())
            self.assertFalse(self.radar.paper_library.start(action='collect', kind='conferences', period='week', year=2026))
        self.assertFalse(self.radar.is_collecting())

    def test_paper_failure_does_not_skip_other_periods_and_month_is_first(self):
        self.configure([source()])
        with self.radar.reader() as reader:
            reader.disable_feed_updates(self.radar.sources[0]['url'])
        with patch.object(self.radar.personalizer, 'run', return_value={'status':'ok', 'processed':0}) as ai, \
                patch.object(self.radar.paper_library, 'capture', side_effect=[ValueError('broken conference'),
                    {'id':2, 'status':'ready'}, {'id':3, 'status':'ready'}, {'id':4, 'status':'ready'}]) as capture:
            result = self.radar.collect()
        self.assertEqual([c.args[:2] for c in capture.call_args_list],
                         [('conferences','week'), ('papers','journals'), ('papers','arxiv-month'), ('papers','arxiv-week')])
        self.assertEqual([r['status'] for r in result['paper_batches']], ['error','ok','ok','ok'])
        self.assertEqual(ai.call_args_list[0].kwargs, {'automatic': True, 'days': 30, 'refresh_rankings': False})
        self.assertEqual([c.kwargs['library_batch'] for c in ai.call_args_list[1:]], [2,3,4])

    def test_daily_evaluates_available_papers_while_catalogues_wait(self):
        self.configure([source()])
        with self.radar.reader() as reader:
            reader.disable_feed_updates(self.radar.sources[0]['url'])
        batches = [{'id': i, 'status': 'waiting'} for i in range(1, 5)]
        with patch.object(self.radar.paper_library, 'capture', side_effect=batches), \
                patch.object(self.radar.paper_library, 'evaluate_available', return_value={'status': 'ok', 'processed': 2}) as assess:
            result = self.radar.collect()
        self.assertEqual([call.args[0] for call in assess.call_args_list], batches)
        self.assertEqual(result['paper_batches'][1], {
            'id': 2, 'kind': 'papers', 'period': 'journals', 'status': 'waiting',
            'processed': 2, 'assessment_status': 'ok',
        })

    def test_daily_runs_due_rankings_before_fetching_and_continues_on_budget_pause(self):
        history = self.radar.ranking_history = Mock()
        steps = []
        def rank(now):
            steps.append('rank')
            self.assertTrue(self.radar.is_collecting())
            return {'status': 'budget', 'processed': 0}
        history.evaluate_due.side_effect = rank
        with self.radar.reader() as reader:
            with patch.object(self.radar, 'reader', return_value=reader), \
                    patch.object(reader, 'update_feeds_iter', return_value=[Mock(url=self.radar.sources[0]['url'], value=None)]), \
                    patch.object(self.radar, 'export_digest'), \
                    patch('radar.papers.discover_editions', side_effect=lambda *_: steps.append('discover') or []):
                result = self.radar.collect(due_only=True)
        self.assertEqual(steps, ['rank', 'discover'])
        self.assertEqual(result['rankings']['status'], 'budget')
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['ok'], 1)

    def test_scheduled_web_trigger_uses_due_check_and_keeps_csrf_validation(self):
        client = create_app(self.radar).test_client()
        client.get('/')
        with client.session_transaction() as saved:
            csrf = saved['csrf']
        with patch.object(self.radar, 'start_collection') as start:
            self.assertEqual(client.post('/collect', data={'due_only':'1'}).status_code, 403)
            start.assert_not_called()
            self.assertEqual(client.post('/collect', data={'csrf':csrf, 'due_only':'1'}).status_code, 303)
            start.assert_called_once_with(due_only=True)

    def test_daily_discovery_adds_current_edition_before_programme_and_uses_event_date(self):
        self.configure([conference('osdi', year=2025, edition_url_template='https://osdi.example.org/{year}')])
        html = BeautifulSoup('''<h1>OSDI 2026 — Call for papers</h1>
            <script type="application/ld+json">{"@type":"Event","endDate":"2026-11-20"}</script>''', 'html.parser')
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=html) as fetch:
            self.assertEqual(discover_editions(self.radar, reader), ['OSDI 2026 论文'])
            self.assertEqual(discover_editions(self.radar, reader), [])
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(self.radar.sources[-1]['event_end'], '2026-11-20')
        self.assertFalse(any(s.get('year') == 2027 for s in self.radar.sources))

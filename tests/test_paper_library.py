from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
import requests

from radar.arxiv import collect_arxiv
from radar.core import Radar
from radar.paper_library import read_markdown
from radar.paper_screening import screen_paper
from radar.papers import parse_index
from radar.web import create_app
from test_radar import NOW, RadarFixture, source


def conference(id='osdi', **changes):
    return source(id, **{'kind': 'conference', 'category': '论文', 'parser': 'usenix', 'venue': id.upper(), 'year': 2026,
                        'stage': '会议论文', 'event_end': '2026-07-15', **changes})


def journal():
    return source('tpds', kind='journal', category='论文', venue='TPDS', stage='期刊论文',
                  url='https://api.crossref.org/journals/1045-9219/works')


class PaperLibraryTest(RadarFixture):
    def setUp(self):
        super().setUp()
        for target in ('radar.paper_library.utcnow', 'radar.personalization.utcnow', 'radar.arxiv.utcnow'):
            clock = patch(target, return_value=NOW)
            clock.start()
            self.addCleanup(clock.stop)
        self.sleep = patch('radar.personalization.time.sleep').start()
        self.addCleanup(patch.stopall)

    def setup_sources(self, sources):
        self.radar = self.make_radar(sources)
        self.radar.config['paper_library'] = True
        self.lib = self.radar.paper_library
        self.ai = self.radar.personalizer

    def enable(self, **settings):
        cfg = self.ai.load()
        cfg['settings'].update(enabled=True, automatic=True, base_url='http://127.0.0.1:1/v1', model='fixture', daily_tokens=1000000)
        cfg['settings'].update(settings)
        self.ai.save(**cfg)
        return cfg

    def add_paper(self, id='one', summary='A complete abstract', feed=None, **changes):
        feed = feed or self.radar.sources[0]['url']
        self.add(id, title='A systems paper ' + id, summary=summary, feed=feed, **changes)

    def catalogue(self, source_index=0, complete=True, **values):
        feed = self.radar.sources[source_index]['url']
        with self.radar.reader() as reader:
            ids = [e.id for e in reader.get_entries(feed=feed)]
            reader.set_tag(feed, 'radar.catalogue', {'complete': complete, 'expected': len(ids), 'ids': ids,
                                                   'start': (NOW - timedelta(days=35)).isoformat(), 'cutoff': NOW.isoformat(), **values})

    def reply(self, **overrides):
        def respond(*args, **kw):
            docs = json.loads(kw['json']['messages'][1]['content'])['articles']
            items = [{'id': p['id'], 'score': 20, 'decision': 'skip', 'confidence': 'low', 'title': '研究线索',
                      'summary': '原始摘要中的机制', 'reason': '与画像关系较弱', 'next_step': '核对实验条件', **overrides} for p in docs]
            return Mock(status_code=200, json=lambda: {'choices': [{'message': {'content': json.dumps({'items': items})}}],
                'usage': {'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150}})
        return respond

    def manual(self, group, text):
        folder = self.lib.materials_root / group['folder']
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'papers.md'
        path.write_text(text, encoding='utf-8')
        return path

    def test_legacy_scores_split_between_tabs_and_independent_journal_publication(self):
        self.setup_sources([source('arxiv', kind='arxiv', category='论文', stage='预印本'),
                            journal(), source('tcc', kind='journal', category='论文', stage='期刊论文',
                                              venue='TCC', url='https://api.crossref.org/journals/2168-7161/works')])
        cfg = self.ai.load()
        self.add_paper('preprint', link='https://arxiv.org/abs/2611.12345')
        self.catalogue()
        legacy = self.lib.capture('papers', 'month')
        for group, score, suffix in zip(legacy['groups'][1:], (93, 96), ('TPDS', 'TCC')):
            selected = self.lib.choose_issue(legacy['id'], group['id'], '12', '3')
            group = next(g for g in selected['groups'] if g['id'] == group['id'])
            self.manual(group, f'# A journal paper from {suffix}\n\n## 摘要\nVerified complete abstract.')
            self.lib.confirm(legacy['id'], group['id'], 1, 'Official issue contents checked')
        legacy = self.lib.load(legacy['id'])
        scores = {'arxiv': 95, 'tpds': 93, 'tcc': 96}
        with self.ai.db() as db:
            for paper in legacy['papers']:
                score = scores[paper['source_id']]
                result = {'score': score, 'decision': 'read', 'confidence': 'high', 'reason': '直接相关',
                          'title': '研究线索', 'summary': '研究机制', 'next_step': '核对实验条件'}
                db.execute('INSERT INTO cache VALUES(?,?,?)', (self.ai.key(paper, cfg), json.dumps(result), NOW.isoformat()))
        self.lib.finish(legacy['id'], {'status': 'ok'})
        client = create_app(self.radar).test_client()

        def cards(url):
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            return [card.get_text(' ', strip=True) for card in
                    BeautifulSoup(response.data, 'html.parser').select('.paper-ranking .card')]

        with patch('radar.personalization.requests.post') as model:
            self.assertEqual(len(cards('/papers')), 3)
            journals = cards('/papers?board=journals')
            self.assertEqual(len(journals), 2)
            self.assertIn('IEEE TCC · 第 12 卷第 3 期 · CCF B', journals[0])
            self.assertIn('IEEE TPDS · 第 12 卷第 3 期 · CCF A', journals[1])
            self.assertEqual(len(cards('/papers?board=arxiv&period=month')), 1)
            exported = client.get(f'/paper-library/{legacy["id"]}/ranking.md?period=journals').get_data(as_text=True)
            self.assertNotIn('A systems paper preprint', exported)
            self.catalogue(complete=False)
            arxiv = self.lib.capture('papers', 'arxiv-month', force=True)
            journals_batch = self.lib.capture('papers', 'journals', force=True)
            self.assertEqual(arxiv['status'], 'waiting')
            self.assertEqual(journals_batch['status'], 'ready')
            self.assertEqual(self.lib.evaluation_queue(journals_batch['id'], cfg), [])
            self.assertEqual(self.lib.finish(journals_batch['id'], {'status': 'ok'})['status'], 'published')
            self.assertEqual(cards('/papers?board=journals'), journals)
            self.assertEqual(len(cards('/papers?board=arxiv&period=month')), 1)
            model.assert_not_called()

    def test_page_scopes_separate_conferences_arxiv_journals_and_future(self):
        self.setup_sources([conference(), conference('future', event_end='2026-11-20'),
                            source('arxiv', kind='arxiv', category='论文'), journal()])
        for i, s in enumerate(self.radar.sources):
            self.add_paper(str(i), feed=s['url'])
            self.catalogue(i)
        annual = self.lib.capture('conferences')
        others = self.lib.capture('papers')
        self.assertEqual([p['source_id'] for p in annual['papers']], ['osdi'])
        self.assertEqual({g['kind'] for g in others['groups']}, {'arxiv', 'journal'})
        self.assertTrue(annual['groups'][1]['future'])
        self.assertEqual(annual['status'], 'ready')
        self.assertEqual(others['status'], 'waiting')
        client = create_app(self.radar).test_client()
        with patch('radar.personalization.requests.post') as post:
            for url in ('/conferences', '/papers', '/papers?period=month', '/'):
                self.assertEqual(client.get(url).status_code, 200)
            post.assert_not_called()
        html = client.get('/papers').get_data(as_text=True)
        self.assertNotIn('data-source="osdi"', html)
        self.assertIn('data-source="tpds"', html)

    def test_all_configured_paper_channels_visible_without_batch(self):
        self.setup_sources([conference(), source('arxiv', kind='arxiv'), source('arxiv-cloud', kind='arxiv'),
                            journal(), source('tcc', kind='journal', venue='TCC', url='https://api.crossref.org/journals/2168-7161/works'),
                            source('tocs', kind='journal', venue='TOCS', url='https://api.crossref.org/journals/0734-2071/works', enabled=False)])
        with patch('radar.personalization.requests.post') as model, patch('radar.paper_dates.get_json') as fetch:
            html = BeautifulSoup(create_app(self.radar).test_client().get('/papers').data, 'html.parser')
            channels = html.select('.paper-channel-table [data-channel]')
            self.assertEqual(len(channels), 5)
            self.assertNotIn('osdi', [row['data-channel'] for row in channels])
            self.assertIn('已停用', channels[-1].get_text())
            self.assertIn('今日待检查', channels[2].get_text())
            self.assertIn('尚未检查', channels[2].get_text())
            self.assertIsNone(html.select_one('.paper-channels').find_parent('details'))
            model.assert_not_called()
            fetch.assert_not_called()

    def test_published_papers_show_live_checks_and_new_channels_without_changing_batch(self):
        self.setup_sources([journal()])
        batch = self.lib.capture('papers')
        with self.lib.db() as db:
            db.execute("UPDATE batches SET status='published',published_at=? WHERE id=?", (NOW.isoformat(), batch['id']))
        frozen = self.lib.load(batch['id'])
        with self.radar.reader() as reader:
            reader.set_tag(self.radar.sources[0]['url'], 'radar.monitor', {
                'checked': NOW.isoformat(), 'status': 'unchanged', 'volume': '37', 'number': '11',
                'message': '公开索引未发现新一期（卷 37，期 11）'})
            self.radar.set_health(reader, self.radar.sources[0])
        self.radar.sources.append(source('arxiv-new', kind='arxiv'))
        html = BeautifulSoup(create_app(self.radar).test_client().get('/papers').data, 'html.parser')
        row = html.select_one('[data-channel="tpds"]')
        self.assertIn('今日已检查', row.get_text())
        self.assertIn('卷 37，期 11', row.get_text())
        self.assertIsNotNone(html.select_one('[data-channel="arxiv-new"]'))
        self.assertFalse(html.select_one('.paper-collection').has_attr('open'))
        self.assertEqual(self.lib.load(batch['id']), frozen)

    def test_daily_checks_distinguish_stale_failed_unknown_and_arxiv_results(self):
        self.setup_sources([journal(), source('arxiv', kind='arxiv')])
        src = self.radar.sources[0]
        with self.radar.reader() as reader:
            reader.set_tag(src['url'], 'radar.monitor', {
                'checked': (NOW - timedelta(days=1)).isoformat(), 'status': 'unchanged',
                'message': '公开索引未发现新一期'})
            self.radar.set_health(reader, self.radar.sources[1], new=3, modified=2)
        client = create_app(self.radar).test_client()
        def row():
            return BeautifulSoup(client.get('/papers').data, 'html.parser').select_one('[data-channel="tpds"]').get_text()
        self.assertIn('今日待检查', row())
        self.assertIn('这是上次结果', row())
        html = BeautifulSoup(client.get('/papers').data, 'html.parser')
        self.assertIn('新增 3 篇，更新 2 篇', html.select_one('[data-channel="arxiv"]').get_text())
        with self.radar.reader() as reader:
            self.radar.set_health(reader, src, error='Latest probe failed')
        self.assertIn('检查失败', row())
        self.assertIn('Latest probe failed', row())
        self.assertNotIn('未发现新一期', row())
        with self.radar.reader() as reader:
            reader.set_tag(src['url'], 'radar.monitor', {
                'checked': NOW.isoformat(), 'status': 'unknown', 'message': '无法确认是否更新'})
            self.radar.set_health(reader, src)
        self.assertIn('今日需核对', row())
        self.assertIn('无法确认是否更新', row())

    def test_failure_notice_only_counts_sources_in_the_page_scope(self):
        self.setup_sources([conference(), conference('older', year=2025),
                            source('arxiv', kind='arxiv', category='论文'), journal(), source('blog')])
        client = create_app(self.radar).test_client()
        with self.radar.reader() as reader:
            for index in (1, 2, 4):
                self.radar.set_health(reader, self.radar.sources[index], error='Timed out')
        self.assertNotIn('个来源最近采集失败', client.get('/conferences').get_data(as_text=True))
        self.assertIn('1 个来源最近采集失败', client.get('/papers').get_data(as_text=True))
        self.assertIn('1 个来源最近采集失败', client.get('/conferences?year=2025').get_data(as_text=True))
        for query, group, label in (('', 'tech', '技术与开源'),
                                    ('?group=unknown', 'tech', '技术与开源'),
                                    ('?group=papers', 'papers', '预印本与期刊')):
            page = BeautifulSoup(client.get('/sources' + query).data, 'html.parser')
            self.assertEqual(page.select_one('.source-tabs [aria-current=page]')['href'], f'/sources?group={group}')
            self.assertEqual([section['aria-label'] for section in page.select('.source-group')], [label])
            self.assertIn('检查失败 1', page.select_one('.scope-note').get_text(' ', strip=True))
        with self.radar.reader() as reader:
            self.radar.set_health(reader, self.radar.sources[0], error='Timed out')
        self.assertIn('1 个来源最近采集失败', client.get('/conferences').get_data(as_text=True))
        self.assertIn('1 个来源最近采集失败', client.get('/papers').get_data(as_text=True))

    def test_missing_abstract_and_unknown_catalogue_block_all_model_calls(self):
        self.setup_sources([conference()])
        self.enable()
        self.add_paper(summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        self.assertEqual(batch['status'], 'waiting')
        with patch('radar.personalization.requests.post') as post:
            with self.assertRaises(ValueError):
                self.ai.run(library_batch=batch['id'])
            self.ai.run()
            post.assert_not_called()
        self.assertEqual(self.lib.load(batch['id'])['status'], 'waiting')

    def test_journal_page_uses_latest_health_without_changing_confirmed_inventory(self):
        self.setup_sources([journal()])
        src = self.radar.sources[0]
        with self.radar.reader() as reader:
            self.radar.set_health(reader, src, error='Old proxy connection refused')
        batch = self.lib.capture('papers')
        batch = self.lib.choose_issue(batch['id'], src['id'], '14', '4')
        self.manual(batch['groups'][0], '# A current issue paper\n\n## 摘要\nA complete abstract.')
        confirmed = self.lib.confirm(batch['id'], src['id'], 1, 'Checked official issue')
        self.assertEqual(confirmed['groups'][0]['error'], 'Old proxy connection refused')
        with self.radar.reader() as reader:
            self.radar.set_health(reader, src)
        client = create_app(self.radar).test_client()
        with patch('radar.personalization.requests.post') as post:
            html = client.get('/papers').get_data(as_text=True)
            self.assertNotIn('Old proxy connection refused', html)
            group = self.lib.view('papers')['batch']['groups'][0]
            self.assertTrue(group['confirmed'])
            self.assertTrue(group['ready'])
            self.assertEqual(group['count'], 1)
            self.assertEqual(group['papers'], confirmed['groups'][0]['papers'])
            self.assertEqual(self.lib.load(batch['id'])['groups'], confirmed['groups'])
            with self.radar.reader() as reader:
                self.radar.set_health(reader, src, error='New connection failure')
            html = client.get('/papers').get_data(as_text=True)
            self.assertIn('New connection failure', html)
            self.assertNotIn('Old proxy connection refused', html)
            post.assert_not_called()

    def test_reviewed_program_exclusions_preserve_data_counts_exports_and_model_scope(self):
        exclusions = [{'id': 'osdi:' + id_, 'title': 'A systems paper ' + id_, 'year': year,
                       'reason': reason, 'evidence': 'https://example.org/evidence'}
                      for id_, year, reason in [('older', 2025, 'Earlier proceedings'),
                                               ('journal', 2026, 'Journal presentation')]]
        self.setup_sources([conference(paper_exclusions=exclusions)])
        self.enable()
        self.add_paper('current', published=NOW.replace(year=2025))
        self.add_paper('older', summary='')
        self.add_paper('journal', summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')

        def check(value):
            group = value['groups'][0]
            self.assertEqual(value['status'], 'ready')
            self.assertEqual([p['id'] for p in value['papers']], ['osdi:current'])
            self.assertEqual((group['expected'], group['count'], group['abstracts']), (1, 1, 1))
            self.assertEqual(group['catalogue_expected'], 3)
            self.assertEqual({p['id'] for p in group['other_papers']}, {'osdi:older', 'osdi:journal'})

        check(batch)
        check(self.lib.import_manual(batch['id']))
        check(self.lib.capture('conferences'))
        fresh = self.lib.capture('conferences', force=True)
        check(fresh)
        self.assertNotIn('A systems paper older', self.lib.export(fresh['id'], missing=True))
        exported = self.lib.export(fresh['id'], collected=True)
        for id_ in ('current', 'older', 'journal'):
            self.assertIn('A systems paper ' + id_, exported)
        html = BeautifulSoup(create_app(self.radar).test_client().get('/conferences').data, 'html.parser')
        self.assertEqual(len(html.select('.other-papers li')), 2)
        self.assertIn('还缺摘要 0 篇', html.get_text(' ', strip=True))
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(library_batch=fresh['id'])['status'], 'ok')
            self.assertEqual(post.call_count, 1)
        articles = json.loads(post.call_args.kwargs['json']['messages'][1]['content'])['articles']
        self.assertEqual([p['title'] for p in articles], ['A systems paper current'])

        self.radar.sources[0].pop('paper_exclusions')
        restored = self.lib.import_manual(batch['id'])
        self.assertEqual(restored['status'], 'waiting')
        self.assertEqual(len(restored['papers']), 3)
        self.assertEqual(restored['groups'][0]['expected'], 3)
        self.assertEqual(len(restored['groups'][0]['missing']), 2)

    def test_current_missing_abstract_still_blocks_after_other_year_excluded(self):
        self.setup_sources([conference(paper_exclusions=[{'id': 'osdi:older', 'title': 'Older paper',
            'year': 2025, 'reason': 'Earlier proceedings', 'evidence': 'https://example.org/evidence'}])])
        self.enable()
        self.add_paper('current', summary='')
        self.add_paper('older', summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        self.assertEqual(batch['groups'][0]['missing'], ['A systems paper current'])
        with patch('radar.personalization.requests.post') as post:
            with self.assertRaises(ValueError):
                self.ai.run(library_batch=batch['id'])
            post.assert_not_called()

    def test_conference_exclusion_rules_validate_evidence_and_source_scope(self):
        rule = {'id': 'osdi:older', 'title': 'Older paper', 'year': 2025,
                'reason': 'Earlier proceedings', 'evidence': 'https://example.org/evidence'}
        for changes in ({'evidence': 42}, {'year': True}, {'id': 'other:older'},
                        {'reason': ''}, {'evidence': 'javascript:alert(1)'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.make_radar([conference(paper_exclusions=[{**rule, **changes}])])
        with self.assertRaises(ValueError):
            self.make_radar([source('osdi', paper_exclusions=[rule])])

    def test_all_finished_conferences_must_be_ready(self):
        self.setup_sources([conference(), conference('fast')])
        self.add_paper('one')
        self.catalogue()
        batch = self.lib.capture('conferences')
        self.assertEqual(batch['status'], 'waiting')
        self.assertIsNone(batch['groups'][1]['expected'])

    def test_markdown_import_fills_abstract_without_touching_reader_and_removal_reverts(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        path = self.manual(batch['groups'][0], '# A systems paper one\n\n## 摘要\n' + '完整摘要' * 300)
        updated = self.lib.import_manual(batch['id'])
        self.assertEqual(updated['status'], 'ready')
        self.assertGreater(len(updated['papers'][0]['summary']), 650)
        self.assertEqual(updated['groups'][0]['import_stats']['filled'], 1)
        with self.radar.reader() as reader:
            self.assertEqual(reader.get_entry((self.radar.sources[0]['url'], 'one')).summary, '')
        path.unlink()
        self.assertEqual(self.lib.import_manual(batch['id'])['status'], 'waiting')

    def test_unknown_directory_can_be_completed_manually_with_explicit_evidence(self):
        self.setup_sources([conference()])
        batch = self.lib.capture('conferences')
        group = batch['groups'][0]
        self.manual(group, '# A completely manual systems paper\n\n## 摘要\nA full abstract.')
        batch = self.lib.import_manual(batch['id'])
        self.assertEqual(batch['status'], 'waiting')
        with self.assertRaises(ValueError):
            self.lib.confirm(batch['id'], group['id'], 2, 'Official list checked')
        batch = self.lib.confirm(batch['id'], group['id'], 1, 'Official list checked')
        self.assertEqual(batch['status'], 'ready')
        self.assertEqual(batch['groups'][0]['confirmation'], 'Official list checked')
        self.manual(group, '# A completely manual systems paper\n\n## 摘要\nChanged abstract.')
        self.assertEqual(self.lib.import_manual(batch['id'])['status'], 'waiting')

    def test_manual_title_correction_keeps_identity_across_import_collection_and_removal(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        original = batch['papers'][0]
        path = self.manual(batch['groups'][0], '# A corrected full systems paper title\n\n'
                           '原目录标题: A systems paper one\nDOI: 10.1234/corrected\n'
                           'URL: https://doi.org/10.1234/corrected\n\n## 摘要\nThe complete supplied abstract.')
        for updated in (self.lib.import_manual(batch['id']), self.lib.import_manual(batch['id']),
                        self.lib.capture('conferences')):
            self.assertEqual(updated['status'], 'ready')
            self.assertEqual(len(updated['papers']), 1)
            self.assertEqual(updated['papers'][0]['id'], original['id'])
            self.assertEqual(updated['papers'][0]['title'], 'A corrected full systems paper title')
            self.assertEqual(updated['papers'][0]['url'], 'https://doi.org/10.1234/corrected')
            self.assertEqual(updated['groups'][0]['import_stats']['filled'], 1)
            self.assertEqual(updated['groups'][0]['import_stats']['added'], 0)
        path.unlink()
        reverted = self.lib.import_manual(batch['id'])
        for key in ('title', 'url', 'summary', 'paper'):
            self.assertEqual(reverted['papers'][0][key], original[key])
        self.assertEqual(reverted['status'], 'waiting')

    def test_unknown_or_empty_original_title_reports_error_without_adding_a_paper(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        for original in ('A nonexistent indexed title', ''):
            self.manual(batch['groups'][0], '# Corrected title\n\n原目录标题: ' + original +
                        '\nDOI: 10.1234/corrected\n\n## 摘要\nA full abstract.')
            updated = self.lib.import_manual(batch['id'])
            self.assertTrue(updated['groups'][0]['errors'])
            self.assertEqual(len(updated['papers']), 1)
            self.assertEqual(updated['groups'][0]['import_stats']['added'], 0)
            self.assertEqual(updated['status'], 'waiting')

    def test_malformed_manual_document_is_reported_and_prevents_model(self):
        self.setup_sources([conference()])
        self.add_paper()
        self.catalogue()
        batch = self.lib.capture('conferences')
        self.manual(batch['groups'][0], '# An extra paper\n\n## 摘要\n待补充')
        batch = self.lib.import_manual(batch['id'])
        self.assertEqual(batch['status'], 'waiting')
        self.assertTrue(batch['groups'][0]['errors'])

    def test_rank_all_including_low_score_low_confidence_and_full_abstract_cache(self):
        self.setup_sources([conference()])
        self.enable()
        for i in range(12):
            self.add_paper(str(i), summary='abstract ' * 200)
        self.catalogue()
        batch = self.lib.capture('conferences')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(library_batch=batch['id'])['processed'], 12)
            docs = json.loads(post.call_args_list[0].kwargs['json']['messages'][1]['content'])['articles']
            self.assertEqual(post.call_args_list[0].kwargs['timeout'], (8, 180))
            self.assertEqual(len(docs), 5)
            self.assertGreater(len(docs[0]['excerpt']), 650)
            self.assertEqual(self.ai.run(library_batch=batch['id'])['processed'], 0)
            self.assertEqual(post.call_count, 3)
        batch = self.lib.load(batch['id'])
        self.assertEqual(batch['status'], 'published')
        self.assertEqual(len(batch['ranking']), 12)
        self.assertEqual([p['rank'] for p in batch['ranking']], list(range(1, 13)))
        self.assertTrue(all(p['ai']['decision'] == 'skip' for p in batch['ranking']))
        self.assertEqual(len(self.lib.view('conferences')['ranking']), 12)
        self.assertIn('abstract abstract', self.lib.export(batch['id']))

    def test_failure_retries_five_times_and_never_publishes_partial(self):
        self.setup_sources([conference()])
        self.enable()
        for i in range(11):
            self.add_paper(str(i))
        self.catalogue()
        batch = self.lib.capture('conferences')
        count = [0]
        def response(*args, **kw):
            count[0] += 1
            if count[0] > 1:
                raise requests.Timeout()
            return self.reply()(*args, **kw)
        with patch('radar.personalization.requests.post', side_effect=response) as post:
            result = self.ai.run(library_batch=batch['id'])
            self.assertEqual(result, {'status': 'error', 'processed': 5})
            self.assertEqual(post.call_count, 7)
        self.assertEqual(self.sleep.call_count, 5)
        self.assertFalse(self.lib.view('conferences')['ranking'])
        self.assertEqual(self.lib.load(batch['id'])['status'], 'error')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(library_batch=batch['id'], retry_failed=True)['processed'], 6)
            self.assertEqual(post.call_count, 2)
        self.assertEqual(len(self.lib.view('conferences')['ranking']), 11)

    def test_budget_pause_and_continue_uses_cache(self):
        self.setup_sources([conference()])
        self.enable(daily_tokens=1000)
        self.add_paper(summary='abstract ' * 500)
        self.catalogue()
        batch = self.lib.capture('conferences')
        with patch('radar.personalization.requests.post') as post:
            self.assertEqual(self.ai.run(library_batch=batch['id'])['status'], 'budget')
            post.assert_not_called()
        self.assertEqual(self.lib.load(batch['id'])['status'], 'budget')

        day = self.ai.status()['day']
        with self.ai.db() as db:
            db.execute("INSERT INTO calls(day,started,keys,items,charged,status) VALUES(?,?,'[]',0,1100,'ok')",
                       (day, NOW.isoformat()))
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(library_batch=batch['id'], ignore_budget=True),
                             {'status': 'ok', 'processed': 1})
            self.assertEqual(post.call_count, 1)
        self.assertEqual(self.lib.load(batch['id'])['status'], 'published')
        self.assertEqual(self.ai.load()['settings']['daily_tokens'], 1000)
        self.assertEqual(self.ai.status()['charged'], 1250)
        with patch('radar.personalization.requests.post') as post:
            self.assertEqual(self.ai.run(library_batch=batch['id'], ignore_budget=True)['processed'], 0)
            post.assert_not_called()

        self.add_paper('new')
        self.catalogue()
        next_batch = self.lib.capture('conferences', force=True)
        with patch('radar.personalization.requests.post') as post:
            self.assertEqual(self.ai.run(library_batch=next_batch['id'])['status'], 'budget')
            post.assert_not_called()

    def test_budget_override_is_only_for_manual_paper_batches(self):
        self.setup_sources([conference()])
        with self.assertRaisesRegex(ValueError, '仅手动论文批次'):
            self.ai.run(ignore_budget=True)
        with self.assertRaisesRegex(ValueError, '仅手动论文批次'):
            self.ai.run(automatic=True, library_batch=1, ignore_budget=True)

    def test_dated_budget_exemption_also_applies_to_paper_batches(self):
        self.setup_sources([conference()])
        self.enable(daily_tokens=1000)
        self.add_paper(summary='abstract ' * 500)
        self.catalogue()
        batch = self.lib.capture('conferences')
        saved = self.ai.stored()
        saved['budget_unlimited_day'] = self.ai.status()['day']
        self.ai.path.write_text(json.dumps(saved), encoding='utf-8')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(library_batch=batch['id']), {'status': 'ok', 'processed': 1})
            post.assert_called_once()
        self.assertEqual(self.lib.load(batch['id'])['status'], 'published')
        self.assertEqual(self.ai.load()['settings']['daily_tokens'], 1000)

    def test_added_conference_reuses_saved_assessments_after_restart(self):
        self.setup_sources([conference()])
        self.radar.config_path.write_text(json.dumps(self.radar.config), encoding='utf-8')
        self.enable()
        self.add_paper('existing')
        self.catalogue()
        first = self.lib.capture('conferences')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.ai.run(library_batch=first['id'])
            self.assertEqual(post.call_count, 1)
        self.radar.config['sources'].append(conference('fast'))
        self.radar.config_path.write_text(json.dumps(self.radar.config), encoding='utf-8')
        self.radar = Radar(self.radar.data_dir, self.radar.config_path)
        self.lib, self.ai = self.radar.paper_library, self.radar.personalizer
        self.add_paper('new', feed=self.radar.sources[1]['url'])
        self.catalogue(1)
        current = self.lib.capture('conferences', force=True)
        self.assertEqual(len(current['papers']), 2)
        self.assertEqual(self.lib.view('conferences')['assessed'], 1)
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            result = self.ai.run(library_batch=current['id'])
            self.assertEqual(result, {'status': 'ok', 'processed': 1})
            self.assertEqual(post.call_count, 1)
        articles = json.loads(post.call_args.kwargs['json']['messages'][1]['content'])['articles']
        self.assertEqual([p['title'] for p in articles], ['A systems paper new'])
        self.assertEqual(len(self.lib.load(current['id'])['ranking']), 2)
        with patch('radar.personalization.requests.post') as post:
            self.assertEqual(self.ai.run(library_batch=current['id'])['processed'], 0)
            post.assert_not_called()

    def test_profile_change_keeps_previous_rank_and_batch_snapshot_is_frozen(self):
        self.setup_sources([conference()])
        cfg = self.enable()
        self.add_paper()
        self.catalogue()
        batch = self.lib.capture('conferences')
        with patch('radar.personalization.requests.post', side_effect=self.reply()):
            self.ai.run(library_batch=batch['id'])
        self.add_paper('two')
        self.catalogue()
        new = self.lib.capture('conferences', force=True)
        self.assertEqual(len(self.lib.load(batch['id'])['papers']), 1)
        self.assertEqual(len(new['papers']), 2)
        self.assertEqual(len(self.lib.view('conferences')['ranking']), 1)
        cfg['profile']['goal'] = 'A changed research goal'
        self.ai.save(**cfg)
        self.assertTrue(self.lib.view('conferences')['stale'])
        self.assertEqual(len(self.lib.view('conferences')['ranking']), 1)
        view = self.lib.view('conferences')
        self.assertEqual((view['first_pending'], view['reevaluation_pending']), (1, 1))
        page = create_app(self.radar).test_client().get('/conferences').get_data(as_text=True)
        self.assertIn('首次评估（1 篇）', page)
        self.assertIn('重评已有评分（1 篇）', page)
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(library_batch=new['id'], automatic=True)['processed'], 1)
            first = json.loads(post.call_args.kwargs['json']['messages'][1]['content'])['articles']
            self.assertEqual([paper['title'] for paper in first], ['A systems paper two'])
            self.assertEqual(self.lib.published_board('conferences', 'year', NOW.year)['id'], batch['id'])
            self.assertEqual(self.ai.run(library_batch=new['id'], reevaluate=True)['processed'], 1)
            previous = json.loads(post.call_args.kwargs['json']['messages'][1]['content'])['articles']
            self.assertEqual([paper['title'] for paper in previous], ['A systems paper one'])
        self.assertEqual(len(self.lib.load(new['id'])['ranking']), 2)

    def test_early_scores_remain_known_after_profile_change(self):
        self.setup_sources([conference()])
        cfg = self.enable()
        self.add_paper()
        self.add_paper('missing', summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        self.assertEqual(batch['status'], 'waiting')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.lib.perform('evaluate_ready', 'conferences', 'year', NOW.year, batch['id'])
            post.assert_called_once()
        cfg['profile']['goal'] = 'A changed goal after the early evaluation'
        self.ai.save(**cfg)
        view = self.lib.view('conferences')
        self.assertEqual((view['first_pending'], view['reevaluation_pending']), (0, 1))
        with patch('radar.personalization.requests.post') as post:
            self.lib.perform('evaluate_ready', 'conferences', 'year', NOW.year, batch['id'])
            post.assert_not_called()

    def test_shared_queue_skips_repeated_and_cached_inputs(self):
        self.setup_sources([conference()])
        cfg = self.enable()
        self.add_paper()
        self.catalogue()
        paper, = self.lib.capture('conferences')['papers']
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.evaluate_queue([paper, paper], cfg, self.ai.status())['processed'], 1)
            self.assertEqual(self.ai.evaluate_queue([paper], cfg, self.ai.status())['processed'], 0)
            post.assert_called_once()

    def test_journals_use_latest_published_issue_and_need_catalogue_confirmation(self):
        self.setup_sources([journal()])
        for id, issue, stamp in [('old', '1', '2026-06'), ('current', '2', '2026-10'), ('future', '3', '2027-01')]:
            self.add_paper(id)
            with self.radar.reader() as reader:
                reader.set_tag((self.radar.sources[0]['url'], id), 'radar.paper', {'volume': '4', 'issue': issue,
                    'journal': True, 'dates': [{'kind': 'published_print', 'value': stamp, 'precision': 'month'}]})
        self.catalogue()
        batch = self.lib.capture('papers')
        self.assertEqual([p['title'] for p in batch['papers']], ['A systems paper current'])
        self.assertEqual(batch['status'], 'waiting')
        self.assertTrue(batch['groups'][0]['folder'].endswith('/v4-i2'))

    def test_waiting_journals_auto_assess_complete_abstracts_and_preview_scores(self):
        self.setup_sources([journal()])
        self.enable()
        stale_warning = '3 篇尚无公开摘要，保留待补查；不会按低相关直接略过。其他采集提示。'
        src = self.radar.sources[0]
        with self.radar.reader() as reader:
            self.radar.set_health(reader, src, warning=stale_warning)
            reader.set_tag(src['url'], 'radar.monitor', {'warning': stale_warning})
        for name, summary in [('complete', 'A complete abstract'), ('missing', '')]:
            self.add_paper(name, summary=summary)
            with self.radar.reader() as reader:
                reader.set_tag((self.radar.sources[0]['url'], name), 'radar.paper', {
                    'volume': '4', 'issue': '2', 'journal': True,
                    'dates': [{'kind': 'published_print', 'value': '2026-10', 'precision': 'month'}],
                })
        self.catalogue(complete=False)
        batch = self.lib.capture('papers', 'journals')
        self.assertEqual(batch['status'], 'waiting')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.lib.perform('import', 'papers', 'journals', NOW.year, batch['id'])
            docs = json.loads(post.call_args.kwargs['json']['messages'][1]['content'])['articles']
            self.assertEqual([p['title'] for p in docs], ['A systems paper complete'])
            self.assertEqual(self.lib.evaluate_available(batch, automatic=True)['processed'], 0)
            post.assert_called_once()
        view = self.lib.view('papers', 'journals')
        self.assertEqual(view['assessed'], 1)
        self.assertEqual(view['batch']['status'], 'waiting')
        self.assertEqual(len(view['ranking']), 1)
        self.assertEqual(view['previous']['id'], batch['id'])
        page = create_app(self.radar).test_client().get('/papers?board=journals').get_data(as_text=True)
        self.assertIn('A systems paper complete', page)
        self.assertNotIn('尚无公开摘要', page)
        self.assertIn('其他采集提示', page)
        self.assertNotIn('确认目录完整', page)
        self.assertNotIn('当前预览已有评分', page)

    def test_web_abstract_supplement_scores_only_selected_paper_and_survives_recapture(self):
        self.setup_sources([conference()])
        self.enable()
        self.add_paper('known')
        self.add_paper('missing', summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        missing = next(p for p in batch['papers'] if not p['summary'])
        client = create_app(self.radar).test_client()
        self.assertIn('保存并评估', client.get('/conferences').get_data(as_text=True))
        with client.session_transaction() as session:
            session['csrf'] = 'fixture'
        data = {'csrf': 'fixture', 'year': NOW.year, 'batch': batch['id'],
                'group': missing['source_id'], 'paper_id': missing['id'], 'summary': 'The pasted abstract.'}

        def run_inline(**kwargs):
            self.lib.perform(**kwargs)
            return True

        with patch.object(self.lib, 'start', side_effect=run_inline), \
                patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            response = client.post('/paper-library/conferences/abstract', data=data, follow_redirects=True)
            self.assertIn(missing['title'], response.get_data(as_text=True))
            post.assert_called_once()
            docs = json.loads(post.call_args.kwargs['json']['messages'][1]['content'])['articles']
            self.assertEqual([(p['title'], p['excerpt']) for p in docs], [(missing['title'], data['summary'])])
        self.assertEqual(self.lib.view('conferences')['assessed'], 1)
        self.assertEqual(self.lib.view('conferences')['ranking'][0]['title'], missing['title'])
        refreshed = self.lib.capture('conferences', force=True)
        updated = next(p for p in refreshed['papers'] if p['id'] == missing['id'])
        self.assertEqual(updated['summary'], data['summary'])
        self.assertEqual(updated['summary_source'], '网页补充摘要')
        with self.assertRaisesRegex(ValueError, '已有摘要'):
            self.lib.supplement_abstract(refreshed['id'], missing['source_id'], missing['id'], 'Different text.')

    def test_routes_validate_csrf_and_cross_scope_batches_and_export_missing(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        client = create_app(self.radar).test_client()
        self.assertEqual(client.post('/paper-library/conferences/evaluate').status_code, 403)
        with client.session_transaction() as session:
            session['csrf'] = 'fixture'
        response = client.post('/paper-library/papers/evaluate', data={'csrf': 'fixture', 'batch': batch['id']})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(client.get(f'/paper-library/{batch["id"]}/missing.md').status_code, 200)
        self.assertEqual(client.get(f'/paper-library/{batch["id"]}/ranking.md').status_code, 400)
        self.assertEqual(client.get('/papers?period=invalid').status_code, 400)

    def test_ambiguous_titles_block_until_dois_distinguish_versions(self):
        self.setup_sources([conference(), conference('fast')])
        for i, s in enumerate(self.radar.sources):
            self.add_paper('one', feed=s['url'])
            self.catalogue(i)
        batch = self.lib.capture('conferences')
        self.assertEqual(batch['status'], 'waiting')
        self.assertIn('同名论文', batch['message'])
        for group in batch['groups']:
            self.manual(group, '# A systems paper one\n\nDOI: 10.1234/shared\n\n## 摘要\nAn abstract.')
        updated = self.lib.import_manual(batch['id'])
        self.assertEqual(updated['status'], 'ready')
        self.assertEqual(len(updated['papers']), 1)

    def test_new_official_parsers_exclude_non_papers(self):
        asplos = source(kind='conference', parser='asplos', venue='ASPLOS', year=2026)
        sigcomm = {**asplos, 'parser': 'sigcomm', 'venue': 'SIGCOMM'}
        html = '<div class="paper"><div class="paper-title">A GPU scheduling mechanism</div><div class="paper-authors">Alice (Lab)</div></div><h2>Keynote</h2>'
        self.assertEqual(len(parse_index(BeautifulSoup(html, 'html.parser'), asplos)), 1)
        html = '<p><b class="paper-title" data-pdf="https://dl.acm.org/doi/10.1145/123.456">A GPU scheduling mechanism</b></p><div class="paper-abstract" hidden>Full official abstract</div><p><b class="paper-title" data-pdf="">An invited talk</b></p><h2>Keynote</h2>'
        result = parse_index(BeautifulSoup(html, 'html.parser'), sigcomm)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['paper']['doi'], '10.1145/123.456')
        self.assertEqual(result[0]['summary'], 'Full official abstract')

    def test_publication_day_not_required_for_annual_conference_ranking(self):
        self.setup_sources([conference()])
        self.add_paper(published=None)
        self.catalogue()
        self.assertEqual(self.lib.capture('conferences')['status'], 'ready')

    def test_frozen_batch_can_receive_later_automatic_abstract_backfill(self):
        self.setup_sources([conference()])
        self.add_paper(summary='')
        self.catalogue()
        batch = self.lib.capture('conferences')
        with self.radar.reader() as reader:
            reader.add_entry({'feed_url': self.radar.sources[0]['url'], 'id': 'one', 'title': 'A systems paper one',
                              'link': 'https://example.org/one', 'summary': 'Automatically filled abstract'}, overwrite=True)
        updated = self.lib.capture('conferences')
        self.assertEqual(updated['id'], batch['id'])
        self.assertEqual(updated['cutoff'], batch['cutoff'])
        self.assertEqual(updated['status'], 'ready')

    def test_choose_current_issue_when_index_lags_and_manual_scope_persists(self):
        self.setup_sources([journal()])
        batch = self.lib.capture('papers')
        updated = self.lib.choose_issue(batch['id'], 'tpds', '14', '4')
        self.assertTrue(updated['groups'][0]['folder'].endswith('/v14-i4'))
        self.manual(updated['groups'][0], '# A current issue paper\n\n## 摘要\nA complete abstract.')
        updated = self.lib.import_manual(batch['id'])
        updated = self.lib.confirm(batch['id'], 'tpds', 1, 'Checked current official issue')
        self.assertEqual(updated['status'], 'ready')
        refreshed = self.lib.capture('papers')
        self.assertEqual(refreshed['groups'][0]['issue'], '4')
        with self.assertRaises(ValueError):
            self.lib.choose_issue(batch['id'], 'tpds', '..', '../../elsewhere')

    def test_rankings_paginate_all_papers_and_export_complete_set(self):
        self.setup_sources([conference()])
        self.enable()
        for i in range(55):
            self.add_paper(str(i))
        self.catalogue()
        batch = self.lib.capture('conferences')
        with patch('radar.personalization.requests.post', side_effect=self.reply()):
            self.ai.run(library_batch=batch['id'])
        client = create_app(self.radar).test_client()
        first = BeautifulSoup(client.get('/conferences').data, 'html.parser')
        last = BeautifulSoup(client.get('/conferences?page=2').data, 'html.parser')
        self.assertEqual(len(first.select('.paper-ranking > li')), 50)
        self.assertEqual(len(last.select('.paper-ranking > li')), 5)
        self.assertEqual(last.select_one('.paper-ranking > li')['value'], '51')
        self.assertIn('## 55.', self.lib.export(batch['id']))

    def test_screening_is_conservative_and_topics_do_not_decide_relevance(self):
        item = {'title': 'Quantum hardware architecture', 'summary': 'Quantum computing.',
                'ai': {'score': 20, 'decision': 'skip', 'confidence': 'high', 'summary': 'Quantum processors.'}}
        screened = screen_paper(item)
        self.assertEqual((screened['state'], screened['topic']), ('excluded', 'hardware'))
        self.assertIn('quantum', screened['evidence'])
        self.assertEqual(screened['origin'], '标题')
        for changes, expected in (({'decision': 'read', 'score': 90}, 'kept'),
                                  ({'confidence': 'low'}, 'review'),
                                  ({'decision': 'uncertain'}, 'review'),
                                  ({'score': 50}, 'kept')):
            self.assertEqual(screen_paper({**item, 'ai': {**item['ai'], **changes}})['state'], expected)
        unclassified = {**item, 'title': 'An unrelated topic', 'summary': 'No topic evidence.',
                        'ai': {**item['ai'], 'summary': 'No topic evidence.'}}
        self.assertEqual(screen_paper(unclassified)['topic'], 'other')
        tokenization = {**item, 'title': 'Static Analysis for Efficient Streaming Tokenization'}
        self.assertEqual(screen_paper(tokenization)['topic'], 'software')

    def test_screening_views_counts_reasons_and_original_export(self):
        self.setup_sources([conference(), conference('fast')])
        cfg = self.enable()
        examples = [
            ('hardware', 'Quantum processor architecture', 20, 'skip', 'high', 0),
            ('related', 'GPU cluster scheduling', 90, 'read', 'high', 0),
            ('uncertain', 'GPU recovery', 88, 'uncertain', 'low', 0),
            ('low', 'Unclear study', 20, 'skip', 'low', 0),
            ('boundary', 'Borderline study', 50, 'skip', 'high', 0),
            ('network', 'Wireless congestion control', 30, 'skip', 'medium', 1),
        ]
        for id_, title, _, _, _, index in examples:
            self.add(id_, feed=self.radar.sources[index]['url'], title=title, summary='A complete abstract.')
        for index in (0, 1):
            self.catalogue(index)
        batch = self.lib.capture('conferences')
        by_title = {p['title']: p for p in batch['papers']}
        with self.ai.db() as db:
            for _, title, score, decision, confidence, _ in examples:
                result = {'score': score, 'decision': decision, 'confidence': confidence, 'title': '研究线索',
                          'summary': title, 'reason': '独立保存的画像匹配理由', 'next_step': '核对适用范围'}
                db.execute('INSERT INTO cache VALUES(?,?,?)', (self.ai.key(by_title[title], cfg), json.dumps(result), NOW.isoformat()))
        self.lib.finish(batch['id'], {'status': 'ok', 'processed': 6})
        client = create_app(self.radar).test_client()
        with patch('radar.personalization.requests.post') as model:
            def get(query=''):
                return BeautifulSoup(client.get('/conferences' + query).data, 'html.parser')
            kept, excluded = get(), get('?screening=excluded')
            self.assertEqual(len(kept.select('.paper-ranking > li')), 4)
            self.assertEqual(len(excluded.select('.paper-ranking > li')), 2)
            self.assertEqual(len(get('?screening=review').select('.paper-ranking > li')), 2)
            self.assertEqual(len(get('?screening=all').select('.paper-ranking > li')), 6)
            self.assertEqual(len(get('?screening=excluded&excluded_topic=hardware').select('.paper-ranking > li')), 1)
            self.assertEqual(len(get('?screening=excluded&source=fast&q=Wireless').select('.paper-ranking > li')), 1)
            self.assertEqual(len(get('?screening=excluded&excluded_topic=hardware&source=fast').select('.paper-ranking > li')), 0)
            self.assertIn('独立保存的画像匹配理由', excluded.select_one('.paper-exclusion-note').get_text())
            self.assertIn('主题归类依据', excluded.get_text())
            self.assertEqual([int(n.get_text()) for n in kept.select('.paper-screen-tabs strong')], [4, 2, 2, 6])
            self.assertIn('## 6.', self.lib.export(batch['id']))
            self.assertEqual(client.get('/conferences?screening=invalid').status_code, 400)
            self.assertEqual(client.get('/conferences?screening=excluded&excluded_topic=invalid').status_code, 400)
            model.assert_not_called()

    def test_model_cache_changes_when_only_end_of_abstract_changes(self):
        self.setup_sources([conference()])
        cfg = self.enable()
        self.add_paper(summary='a' * 1000 + ' first ending')
        self.catalogue()
        item = self.lib.capture('conferences')['papers'][0]
        key = self.ai.key(item, cfg)
        item['summary'] = 'a' * 1000 + ' second ending'
        self.assertNotEqual(key, self.ai.key(item, cfg))

    def test_arxiv_manual_scopes_do_not_leak_between_week_and_month(self):
        self.setup_sources([source('arxiv', kind='arxiv', category='论文')])
        self.add_paper()
        self.catalogue()
        week, month = self.lib.capture('papers'), self.lib.capture('papers', 'month')
        self.assertNotEqual(week['groups'][0]['folder'], month['groups'][0]['folder'])
        self.manual(month['groups'][0], '# A paper from earlier this month\n\n## 摘要\nThe complete abstract.')
        self.assertEqual(len(self.lib.import_manual(week['id'])['papers']), 1)

    def test_stale_arxiv_catalogue_cannot_claim_empty_current_week_is_complete(self):
        self.setup_sources([source('arxiv', kind='arxiv', category='论文')])
        self.catalogue(cutoff=(NOW-timedelta(days=4)).isoformat())
        batch = self.lib.capture('papers')
        self.assertEqual(batch['status'], 'waiting')
        self.assertIn('首次公开的论文', batch['groups'][0]['error'])

    def test_arxiv_page_uses_latest_health_and_preserves_incomplete_range_error(self):
        self.setup_sources([source('arxiv', kind='arxiv', category='论文')])
        src = self.radar.sources[0]
        self.catalogue()
        with self.radar.reader() as reader:
            self.radar.set_health(reader, src, error='Old arXiv proxy connection refused')
        batch = self.lib.capture('papers')
        self.assertTrue(batch['groups'][0]['complete'])
        client = create_app(self.radar).test_client()
        self.assertIn('Old arXiv proxy connection refused', client.get('/papers').get_data(as_text=True))
        with self.radar.reader() as reader:
            self.radar.set_health(reader, src)
        with patch('radar.personalization.requests.post') as post:
            self.assertNotIn('Old arXiv proxy connection refused', client.get('/papers').get_data(as_text=True))
            self.assertEqual(self.lib.load(batch['id'])['groups'], batch['groups'])
            self.catalogue(cutoff=(NOW - timedelta(days=4)).isoformat())
            self.lib.capture('papers')
            html = client.get('/papers').get_data(as_text=True)
            self.assertNotIn('Old arXiv proxy connection refused', html)
            self.assertIn('尚未核齐本时间范围内 arXiv 首次公开的论文', html)
            with self.radar.reader() as reader:
                self.radar.set_health(reader, src, error='New arXiv timeout')
            self.assertIn('New arXiv timeout', client.get('/papers').get_data(as_text=True))
            post.assert_not_called()


    def test_arxiv_snapshot_excludes_historical_entries_outside_current_query(self):
        self.setup_sources([source('arxiv', kind='arxiv', category='论文')])
        self.add_paper('old-query')
        self.add_paper('current-query')
        self.catalogue(ids=['current-query'], expected=1)
        batch = self.lib.capture('papers')
        self.assertEqual([p['id'] for p in batch['papers']], ['arxiv:current-query'])
        self.assertEqual(batch['groups'][0]['expected'], 1)
        with self.radar.reader() as reader:
            self.assertIsNotNone(reader.get_entry((self.radar.sources[0]['url'], 'old-query')))


class ArxivAnnouncementTest(RadarFixture):
    def setUp(self):
        super().setUp()
        self.radar = self.make_radar([source('arxiv', kind='arxiv', category='论文',
            url='https://export.arxiv.org/api/query?search_query=ti%3AGPU&max_results=50')])
        self.clock_arxiv = patch('radar.arxiv.utcnow', return_value=NOW)
        self.clock_arxiv.start()
        self.addCleanup(self.clock_arxiv.stop)

    def test_joins_official_announcement_date_with_local_filter_and_preserves_read_state(self):
        from radar.arxiv_announcements import rss_announcements

        def item(number, title, kind):
            return f'''<item><title>{title}</title><link>https://arxiv.org/abs/2611.{number:05d}v2</link>
                <description>Abstract: Full abstract</description><category>cs.DC</category>
                <pubDate>Wed, 04 Nov 2026 00:00:00 -0500</pubDate><arxiv:announce_type>{kind}</arxiv:announce_type></item>'''

        xml = ('<rss xmlns:arxiv="http://arxiv.org/schemas/atom"><channel><title>cs updates on arXiv.org</title>'
               '<pubDate>Wed, 04 Nov 2026 00:00:00 -0500</pubDate>' + item(1, 'GPU test', 'new') +
               item(2, 'GPU revision', 'replace') + item(3, 'Database test', 'new') + '</channel></rss>')
        day, results = rss_announcements(xml.encode(), self.radar.zone, 'cs')
        self.assertEqual(day.isoformat(), '2026-11-04')
        with self.radar.reader() as reader, patch('radar.arxiv.announcement_window', return_value=(results, NOW - timedelta(days=1), NOW, None)):
            self.assertEqual(collect_arxiv(reader, self.radar.sources[0], self.radar.zone)[:2], (1, 0))
            ref = (self.radar.sources[0]['url'], 'https://arxiv.org/abs/2611.00001')
            reader.set_entry_read(ref, True)
            before = reader.get_entry(ref)
            self.assertEqual(before.published.astimezone(self.radar.zone).date(), day)
            tag = reader.get_tag(self.radar.sources[0]['url'], 'radar.catalogue')
            self.assertEqual((tag['date_basis'], tag['expected'], tag['ids']), ('announcement', 1, [ref[1]]))
            self.assertEqual(collect_arxiv(reader, self.radar.sources[0], self.radar.zone)[:2], (0, 0))
            after = reader.get_entry(ref)
            self.assertEqual(before.last_updated, after.last_updated)
            self.assertTrue(after.read)

    def test_truncated_history_cannot_verify_date(self):
        from datetime import date
        from radar.arxiv_announcements import history_announcements

        html = ('<h1>Catchup results for Computer Science on Wed, 04 Nov 2026</h1>'
                '<p>Total of 2 entries for Wed, 04 Nov 2026</p><h3>New submissions (showing 1 of 2 entries)</h3>'
                '<dl><dt><a href="/abs/2611.00001">one</a></dt><dd><div class="list-title">GPU test</div>'
                '<div class="list-subjects">Systems (cs.DC)</div><p class="mathjax">Full abstract</p></dd></dl>')
        with self.assertRaisesRegex(ValueError, '1/2'):
            history_announcements(html, date(2026, 11, 4), self.radar.zone)

    def test_shared_announcement_history_does_not_claim_missing_days(self):
        from datetime import date, datetime, time
        from radar.arxiv_announcements import RSS_GROUPS, announcement_window

        zone = self.radar.zone
        start = datetime.combine(date(2026, 11, 2), time.min, zone)
        now = start + timedelta(days=2, hours=12)
        with self.radar.reader() as reader, patch('radar.arxiv_announcements.wait_for_arxiv'), \
                patch('radar.arxiv_announcements.requests.get') as get, \
                patch('radar.arxiv_announcements.rss_announcements', return_value=(now.date(), [])), \
                patch('radar.arxiv_announcements.fetch_history', side_effect=requests.Timeout('try again')) as history:
            _, found, _, error = announcement_window(reader, start, now, zone)
            self.assertEqual(found.date(), now.date())
            self.assertIn('try again', error)
            _, second, _, _ = announcement_window(reader, start, now, zone)
            self.assertEqual(second, found)
            self.assertEqual(get.call_count, len(RSS_GROUPS))
            history.assert_called_once()

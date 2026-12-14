from copy import deepcopy
from datetime import timedelta
import json
from unittest.mock import Mock, patch

import requests

from radar.core import Radar
from radar.paper_metadata import (apply_openalex, apply_semantic_scholar, doi_value,
                                  enrich_openalex as enrich_abstracts, enrich_abstracts as enrich_all,
                                  enrich_alternatives, semantic_scholar_match, crossref_abstract_match)
from radar.papers import collect_conference, collect_journal, discover_editions, parse_index
from radar.ranking import ranking_candidates
from radar.web import create_app
from test_papers import conference, soup
from test_paper_dates import LIST, ROW, TITLE
from test_radar import NOW, RadarFixture, source


WORK = {'id': 'https://openalex.org/W123', 'doi': 'https://doi.org/10.1145/123.456',
        'title': TITLE, 'authorships': [{'author': {'display_name': 'Alice One'}}],
        'abstract_inverted_index': {'GPU': [0], 'scheduling': [1], 'abstract': [2]},
        'publication_date': '2026-01-01'}


class MetadataTest(RadarFixture):
    def record(self):
        return parse_index(soup(LIST), conference(parser='sosp'))[0]

    def test_semantic_scholar_requires_exact_identity_and_preserves_existing_content(self):
        work = {'paperId': 'a' * 40, 'title': TITLE, 'externalIds': {'DOI': '10.1145/123.456'},
                'authors': [{'name': 'Alice One'}], 'abstract': 'Full public abstract'}
        record = self.record()
        self.assertTrue(apply_semantic_scholar(record, work))
        self.assertEqual(record['summary'], work['abstract'])
        self.assertEqual(record['paper']['abstract_source'], 'Semantic Scholar')
        self.assertNotIn('dates', record['paper'])
        record['summary'] = 'Official content'
        apply_semantic_scholar(record, work)
        self.assertEqual(record['summary'], 'Official content')
        for field, value in [('title', 'Other paper'), ('paperId', '../bad'), ('authors', [])]:
            self.assertFalse(apply_semantic_scholar(self.record(), {**work, field: value}))
        record = self.record()
        record['paper']['doi'] = '10.1145/other'
        self.assertFalse(apply_semantic_scholar(record, work))
        with self.assertRaises(ValueError):
            apply_semantic_scholar(self.record(), {**work, 'abstract': ['invalid']})

    def test_semantic_scholar_checks_http_shape_and_size(self):
        record = self.record()
        record['paper']['doi'] = '10.1145/123.456'
        responses = [Mock(status_code=404), Mock(status_code=302),
                     Mock(status_code=200, content=b'x', json=Mock(return_value=[])),
                     Mock(status_code=200, content=b'x' * 3_000_001)]
        with patch('radar.paper_metadata.time.sleep'):
            with patch('radar.paper_metadata.requests.get', return_value=responses[0]):
                self.assertFalse(semantic_scholar_match(record))
            for response in responses[1:]:
                with patch('radar.paper_metadata.requests.get', return_value=response), self.assertRaises(ValueError):
                    semantic_scholar_match(record)

    def test_openalex_cooldown_still_tries_other_sources(self):
        record = self.record()
        record['paper']['doi'] = '10.1145/123.456'
        def supplement(r):
            r['summary'] = 'Alternative abstract'
            return True
        with self.radar.reader() as reader:
            reader.set_tag((), 'radar.openalex_paused', NOW.isoformat())
            with patch('radar.paper_metadata.openalex_json') as openalex, patch(
                    'radar.paper_metadata.semantic_scholar_match', side_effect=supplement) as s2, patch(
                    'radar.paper_dates.arxiv_match') as arxiv:
                self.assertEqual(enrich_all(reader, [record]), [])
                openalex.assert_not_called()
                s2.assert_called_once()
                arxiv.assert_not_called()
        self.assertEqual(record['summary'], 'Alternative abstract')

    def test_alternative_failure_cooldown_is_independent_and_success_is_cached(self):
        record = self.record()
        record['paper']['doi'] = '10.1145/123.456'
        with self.radar.reader() as reader, patch(
                'radar.paper_metadata.semantic_scholar_match', side_effect=requests.HTTPError()) as s2, patch(
                'radar.paper_dates.arxiv_match', return_value=False) as arxiv:
            self.assertTrue(enrich_alternatives(reader, [record]))
            self.assertNotIn('checked_at', record['paper']['abstract_checks']['Semantic Scholar'])
            self.assertTrue(enrich_alternatives(reader, [record]))
            s2.assert_called_once()
            arxiv.assert_called_once()
            with patch('radar.core.utcnow', return_value=NOW + timedelta(hours=2)):
                enrich_alternatives(reader, [record])
            self.assertEqual(s2.call_count, 2)
            self.assertEqual(arxiv.call_count, 1)

    def test_alternatives_skip_doi_request_when_unknown_and_advance_after_failure(self):
        first, second = self.record(), self.record()
        with self.radar.reader() as reader, patch('radar.paper_metadata.semantic_scholar_match') as s2, patch(
                'radar.paper_metadata.crossref_abstract_match', return_value=False), patch(
                'radar.paper_dates.arxiv_match', side_effect=requests.Timeout()) as arxiv:
            self.assertTrue(enrich_alternatives(reader, [first, second]))
            s2.assert_not_called()
            arxiv.assert_called_once()
            self.assertNotIn('arXiv', second['paper'].get('abstract_checks', {}))
        self.assertFalse(first['summary'] or second['summary'])

    def test_crossref_doi_discovery_validates_authors_and_ambiguity(self):
        record = self.record()
        record['paper']['abstract_attempted'] = NOW.isoformat()
        with patch('radar.paper_dates.get_json', return_value={'items': [ROW]}):
            self.assertTrue(crossref_abstract_match(record))
        self.assertEqual(record['paper']['doi'], ROW['DOI'])
        self.assertNotIn('abstract_attempted', record['paper'])
        for rows in ([ROW, ROW], [{**ROW, 'author': []}], [{**ROW, 'title': ['Different title']}]):
            with patch('radar.paper_dates.get_json', return_value={'items': rows}):
                self.assertFalse(crossref_abstract_match(self.record()))
        with patch('radar.paper_dates.get_json', return_value={'items': [None]}), self.assertRaises(ValueError):
            crossref_abstract_match(self.record())

    def test_strict_match_abstract_and_unverified_date(self):
        record = self.record()
        self.assertTrue(apply_openalex(record, WORK))
        self.assertEqual(record['summary'], 'GPU scheduling abstract')
        self.assertIsNone(record['published'])
        self.assertEqual(record['paper']['external_dates'][0]['precision'], 'unverified')
        self.assertEqual(record['paper']['abstract_source'], 'OpenAlex')
        for field, value in [('title', 'A different title'), ('doi', '10.1145/different'),
                             ('id', 'https://untrusted.example/W123')]:
            other = deepcopy(WORK)
            other[field] = value
            self.assertFalse(apply_openalex(self.record() | {'paper': {'doi': '10.1145/123.456'}}, other))
        other = deepcopy(WORK)
        other['authorships'] = []
        self.assertFalse(apply_openalex(self.record(), other))
        for value in ('invalid', '10.1145/<script>', '10.1145/a b'):
            self.assertEqual(doi_value(value), '')

    def test_invalid_abstract_positions_rejected(self):
        for inverted in ({'GPU': [1]}, {'GPU': [True]}, {'GPU': [0], 'bad': [0]}, {'bad': [-1]}):
            with self.subTest(inverted=inverted), self.assertRaises(ValueError):
                apply_openalex(self.record(), {**WORK, 'abstract_inverted_index': inverted})

    def test_doi_batch_cache_and_preserve_existing_summary(self):
        record = self.record()
        record['paper']['doi'] = '10.1145/123.456'
        with self.radar.reader() as reader, patch('radar.paper_metadata.openalex_json', return_value=[WORK]) as fetch:
            self.assertEqual(enrich_abstracts(reader, [record]), [])
            self.assertEqual(enrich_abstracts(reader, [record]), [])
            fetch.assert_called_once()
            self.assertEqual(fetch.call_args.args[0]['filter'], 'doi:10.1145/123.456')
        original = 'Official abstract'
        record['summary'] = original
        apply_openalex(record, WORK)
        self.assertEqual(record['summary'], original)

    def test_failure_cooldown_does_not_erase_content(self):
        record = self.record()
        record['paper']['doi'] = '10.1145/123.456'
        with self.radar.reader() as reader, patch('radar.paper_metadata.openalex_json', side_effect=requests.Timeout()) as fetch:
            self.assertTrue(enrich_abstracts(reader, [record]))
            self.assertTrue(enrich_abstracts(reader, [self.record()]))
            fetch.assert_called_once()
            with patch('radar.core.utcnow', return_value=NOW + timedelta(hours=2)), patch(
                    'radar.paper_metadata.openalex_json', return_value=[WORK]):
                self.assertEqual(enrich_abstracts(reader, [record]), [])
                self.assertEqual(record['summary'], 'GPU scheduling abstract')
        self.assertEqual(record['title'], TITLE)

    def test_title_search_rejects_other_author_and_keeps_pending(self):
        record = self.record()
        work = {**WORK, 'authorships': []}
        with self.radar.reader() as reader, patch('radar.paper_metadata.openalex_json', return_value=[work]):
            enrich_abstracts(reader, [record])
        self.assertFalse(record['summary'])
        self.assertIn('未找到', record['paper']['abstract_status'])

    def test_one_title_timeout_does_not_pause_other_channels(self):
        records = [self.record() for _ in range(3)]
        with self.radar.reader() as reader, patch('radar.paper_metadata.openalex_json',
                side_effect=[requests.Timeout(), [WORK], [WORK]]):
            self.assertTrue(enrich_abstracts(reader, records))
            self.assertEqual(sum(bool(r['summary']) for r in records), 2)
            self.assertIsNone(reader.get_tag((), 'radar.openalex_paused', None))

    def test_search_outage_keeps_doi_batch_available(self):
        with self.radar.reader() as reader:
            with patch('radar.paper_metadata.openalex_json', side_effect=requests.Timeout()):
                enrich_abstracts(reader, [self.record() for _ in range(3)])
            self.assertIsNotNone(reader.get_tag((), 'radar.openalex_search_paused', None))
            record = self.record()
            record['paper']['doi'] = '10.1145/123.456'
            with patch('radar.paper_metadata.openalex_json', return_value=[WORK]):
                self.assertEqual(enrich_abstracts(reader, [record]), [])
            self.assertTrue(record['summary'])

    def test_journal_collect_repeat_preserves_flags_and_publication(self):
        journal = source('tcc', kind='journal', url='https://api.crossref.org/journals/2168-7161/works',
                         venue='TCC', category='论文', stage='期刊论文')
        self.radar = self.make_radar([journal])
        row = deepcopy(ROW)
        row['abstract'] = 'Public Crossref abstract'
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value={'items': [row]}):
            self.assertEqual(collect_journal(reader, journal), (1, 0, None))
            item = self.radar.entries()[0]
            reader.set_entry_important(item['refs'][0], True)
            self.assertEqual(collect_journal(reader, journal), (0, 0, None))
        after = self.radar.entries()[0]
        self.assertTrue(after['important'])
        self.assertEqual(after['first_seen'], item['first_seen'])
        self.assertEqual(after['publication_date'], after['published'])
        self.assertEqual(after['summary_source'], 'Crossref')
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value={'items': []}):
            new, modified, warning = collect_journal(reader, journal)
            self.assertEqual((new, modified), (0, 0))
            self.assertIn('公开元数据可能延迟', warning)
            self.assertEqual(len(list(reader.get_entries(feed=journal['url']))), 1)

    def test_journal_rejects_incomplete_pagination(self):
        journal = source('tcc', kind='journal', url='https://api.crossref.org/journals/2168-7161/works', venue='TCC')
        self.radar = self.make_radar([journal])
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value={'items': [ROW] * 100, 'next-cursor': '*'}):
            with self.assertRaises(ValueError):
                collect_journal(reader, journal)
            self.assertEqual(len(list(reader.get_entries())), 0)

    def test_journal_collect_accepts_formatted_title_without_relaxing_doi_match(self):
        journal = source('tcc', kind='journal', url='https://api.crossref.org/journals/2168-7161/works',
                         venue='TCC', category='论文', stage='期刊论文')
        self.radar = self.make_radar([journal])
        row = {**deepcopy(ROW), 'title': ['<i>TriCooling-CAT:</i> A <u>C</u>arbon <u>A</u>nalysis <u>T</u>oolkit'],
               'volume': '14', 'issue': '3', 'abstract': 'Public abstract'}
        with self.radar.reader() as reader, patch('radar.paper_dates.get_json', return_value={'items': [row]}):
            self.assertEqual(collect_journal(reader, journal, issue=('14', '3')), (1, 0, None))
        item = self.radar.entries()[0]
        self.assertEqual(item['title'], 'TriCooling-CAT: A C arbon A nalysis T oolkit')
        self.assertEqual(item['summary'], 'Public abstract')
        from radar.paper_dates import apply_crossref
        record = {'title': item['title'], 'summary': '', 'authors': [],
                  'paper': {'doi': '10.1145/different'}, 'published': None}
        self.assertFalse(apply_crossref(record, row))

    def test_socc_badge_cleanup_preserves_old_identity_and_flags(self):
        source_ = conference('socc', parser='socc')
        self.radar = self.make_radar([source_])
        old_title = TITLE + ' Industry'
        old_id = 'legacy-id'
        self.add(old_id, title=old_title, link=source_['url'] + '#paper-2', published=None)
        with self.radar.reader() as reader:
            reader.set_entry_important((source_['url'], old_id), True)
            html = f'<li id="paper-2"><div class="ptitle">{TITLE} <span class="badge">Industry</span></div><div class="authors">Alice One</div></li>'
            with patch('radar.papers.page', side_effect=lambda _: soup(html)):
                collect_conference(reader, source_)
        items = self.radar.entries()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['id'], old_id)
        self.assertEqual(items[0]['title'], TITLE)
        self.assertTrue(items[0]['important'])

    def test_editions_discovery_persists_and_checks_year(self):
        source_ = conference('sosp', parser='sosp',
                             url='https://sigops.org/s/conferences/sosp/2025/accepted.html',
                             edition_url_template='https://sigops.org/s/conferences/sosp/{year}/accepted.html')
        source_['year'] = 2025
        source_['paper_exclusions'] = [{'id': source_['id'] + ':older', 'title': 'Older paper',
            'year': 2024, 'reason': 'Earlier proceedings', 'evidence': 'https://example.org/earlier'}]
        self.radar = self.make_radar([source_])
        with self.radar.reader() as reader, patch('radar.papers.page', side_effect=lambda url:
                soup('<h1>SOSP 2026</h1>' + LIST if '/2026/' in url else '<h1>SOSP 2027 Call for Papers</h1>')) as fetch:
            self.assertEqual(discover_editions(self.radar, reader), ['SOSP 2026 论文'])
            self.assertEqual(discover_editions(self.radar, reader), [])
            self.assertEqual(fetch.call_count, 1)
            self.assertIsNotNone(reader.get_feed('https://sigops.org/s/conferences/sosp/2026/accepted.html', None))
            self.assertIsNone(reader.get_feed('https://sigops.org/s/conferences/sosp/2027/accepted.html', None))
        configured = json.loads(self.radar.config_path.read_text(encoding='utf-8'))['sources']
        self.assertEqual([s['year'] for s in configured], [2025, 2026])
        self.assertNotIn('paper_exclusions', configured[1])
        Radar(self.root / 'data', self.radar.config_path)

    def test_three_date_scopes_and_missing_abstract_queue(self):
        self.radar = self.make_radar([conference('sosp', parser='sosp')])
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(LIST)):
            collect_conference(reader, self.radar.sources[0])
        client = create_app(self.radar).test_client()
        item = self.radar.entries()[0]
        self.assertEqual(ranking_candidates([item], NOW, 'discovered'), [])
        self.assertEqual(len(ranking_candidates([item], NOW, 'discovered', require_summary=False)), 1)
        with self.radar.reader() as reader:
            reader.add_entry({'feed_url': item['feed_url'], 'id': item['id'], 'link': item['url'],
                              'title': item['title'], 'summary': 'GPU systems abstract'}, overwrite=True)
        item = self.radar.entries()[0]
        self.assertEqual(len(ranking_candidates([item], NOW, 'discovered')), 1)
        self.assertEqual(ranking_candidates([item], NOW), [])
        self.assess()
        self.assertEqual(len(self.radar.select(self.radar.entries(), days=7, paper=True, paper_scope='discovered')), 1)
        self.assertEqual(self.radar.select(self.radar.entries(), days=7, paper=True), [])
        for scope in ('first', 'publication', 'discovered'):
            response = client.get('/?days=7&paper_scope=' + scope)
            self.assertEqual(response.status_code, 200)
            self.assertIn('paper_scope=' + scope, response.get_data(as_text=True))
            self.assertEqual(client.get('/digest.md?days=7&paper_scope=' + scope).status_code, 200)
        text = client.get('/?paper_scope=discovered').get_data(as_text=True)
        self.assertIn('不代表本周或本月的新成果', text)
        with client.session_transaction() as session:
            csrf = session['csrf']
        with patch.object(self.radar.personalizer, 'start') as start:
            response = client.post('/personalization/run', data={'csrf': csrf, 'days': '7', 'paper_scope': 'discovered', 'return_to': 'ranking'})
            start.assert_called_once_with(retry_failed=False, days=7, ecosystem='', paper_scope='discovered')
            self.assertIn('paper_scope=discovered', response.location)
        status = self.radar.personalizer.status()
        status['last'] = {'status': 'error', 'message': '已重试 5 次仍失败，本批停止'}
        status['last_by_scope']['overview'] = status['last']
        status['key_error'] = ''
        with patch.object(self.radar.personalizer, 'status', return_value=status):
            text = client.get('/?paper_scope=discovered').get_data(as_text=True)
        self.assertIn('已重试 5 次仍失败', text)
        self.assertIn('重试失败条目', text)
        self.assertIn('name="retry_failed" value="1"', text)

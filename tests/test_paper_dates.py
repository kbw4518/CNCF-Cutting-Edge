from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock, patch

import requests

from radar.core import parse_time
from radar.paper_dates import apply_crossref, arxiv_match, date_value, formal_day, remember_date, wait_for_arxiv
from radar.papers import collect_conference, mlsys_detail, parse_index, proceedings_date
from radar.web import create_app
from test_papers import conference, soup, USENIX
from test_radar import NOW, RadarFixture


TITLE = 'GPU scheduling with fair isolation'
LIST = f'<ul class="paperlist"><li><b>{TITLE}</b><em>Alice One; Bob Two</em></li></ul>'
DETAIL = f'''<meta name="citation_title" content="{TITLE}"><meta name="citation_publication_date" content="2026">
<meta name="citation_author" content="Alice One"><pre>year = {{2026}},\nmonth = may</pre>'''
ROW = {'DOI': '10.1145/123.456', 'title': [TITLE], 'author': [{'given': 'Alice', 'family': 'One'}],
       'type': 'proceedings-article', 'container-title': ['SOSP 2026'],
       'published-online': {'date-parts': [[2026, 5, 18]]},
       'published-print': {'date-parts': [[2026, 5, 19]]},
       'created': {'date-parts': [[2026, 5, 1]]}}
ATOM = f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>{TITLE}</title>
<id>http://arxiv.org/abs/2604.12345v2</id><author><name>Alice One</name></author>
<published>2026-04-02T12:34:56Z</published><updated>2026-06-03T09:00:00Z</updated></entry></feed>'''


class PaperDateTest(RadarFixture):
    def setUp(self):
        super().setUp()
        self.no_arxiv_wait = patch('radar.paper_dates.wait_for_arxiv')
        self.no_arxiv_wait.start()
        self.addCleanup(self.no_arxiv_wait.stop)

    def setup_sosp(self):
        self.radar = self.make_radar([conference('sosp', parser='sosp', enrich_dates=True,
                                                crossref_prefix='10.1145/123.', crossref_title='SOSP 2026')])
        return self.radar.sources[0]

    def test_date_precision_validation(self):
        self.assertEqual(date_value('2026'), ('2026', 'year'))
        self.assertEqual(date_value('2026/05'), ('2026-05', 'month'))
        self.assertEqual(date_value('2026-05-18'), ('2026-05-18', 'day'))
        for value in ('2026-02-30', '2026-13', '2026-1', '2026-05-00', '0', True, ''):
            self.assertIsNone(date_value(value))

    def test_crossref_identity_and_unrelated_dates(self):
        record = parse_index(soup(LIST), conference(parser='sosp'))[0]
        unrelated = deepcopy(ROW)
        unrelated['author'] = [{'given': 'Someone', 'family': 'Else'}]
        self.assertFalse(apply_crossref(record, unrelated))
        self.assertNotIn('doi', {k: v for k, v in record['paper'].items() if v})
        row = deepcopy(ROW)
        row.pop('published-online')
        row.pop('published-print')
        self.assertTrue(apply_crossref(record, row))
        self.assertIsNone(record['published'])
        self.assertNotIn('dates', record['paper'])
        record['paper']['doi'] = '10.1145/different'
        self.assertFalse(apply_crossref(record, ROW))
        record['paper']['doi'] = ROW['DOI']
        self.assertTrue(apply_crossref(record, ROW))
        self.assertTrue(record['published'].startswith('2026-05-18'))
        self.assertEqual(len(record['paper']['dates']), 2)

    def test_month_is_not_promoted_to_a_day(self):
        record = parse_index(soup(USENIX), conference())[0]
        with patch('radar.papers.page', return_value=soup(DETAIL)):
            mlsys_detail(record)
        self.assertIsNone(formal_day(record['paper']))
        self.assertIsNone(record['published'])
        self.assertEqual(record['paper']['dates'][0]['value'], '2026-05')
        self.assertEqual(record['paper']['dates'][0]['precision'], 'month')

    def test_availability_wording_is_required(self):
        source = conference()
        text = '<p>Papers are available to everyone beginning on Monday, July 13.</p>'
        self.assertEqual(proceedings_date(soup(text), source), '2026-07-13')
        self.assertIsNone(proceedings_date(soup('<meta property="article:published_time" content="2026-01-01"><p>Conference July 13–15</p>'), source))

    def test_bulk_cache_repeat_and_failure_preserve_dates_flags_and_first_seen(self):
        source = self.setup_sosp()
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(LIST)), patch(
                'radar.paper_dates.get_json', return_value={'items': [ROW]}) as get:
            self.assertEqual(collect_conference(reader, source)[:2], (1, 0))
            first = self.radar.entries()[0]
            reader.set_entry_read(first['refs'][0], True)
            reader.set_entry_important(first['refs'][0], True)
            self.assertEqual(collect_conference(reader, source)[:2], (0, 0))
            get.assert_called_once()
            with patch('radar.core.utcnow', return_value=NOW + timedelta(days=8)), patch(
                    'radar.paper_dates.get_json', side_effect=requests.Timeout()):
                self.assertIn('Crossref', collect_conference(reader, source)[2])
        after = self.radar.entries()[0]
        self.assertTrue(after['read'] and after['important'])
        self.assertEqual(after['first_seen'], first['first_seen'])
        self.assertEqual(after['published'], parse_time('2026-05-18T00:00:00+00:00'))
        self.assertEqual(after['paper_dates'], first['paper_dates'])
        client = create_app(self.radar).test_client()
        text = client.get('/?view=all&type=paper&days=0&scope=all').get_data(as_text=True)
        self.assertIn('论文日期与依据', text)
        self.assertIn('在线发表：2026-05-18', text)
        self.assertIn('印刷出版：2026-05-19', text)

    def test_detail_and_negative_results_are_cached(self):
        self.radar = self.make_radar([conference(enrich_dates=True)])
        source = self.radar.sources[0]
        index = soup(USENIX + '<p>available to everyone on Tuesday, February 24.</p>')
        with self.radar.reader() as reader, patch('radar.papers.page', side_effect=[index, soup(DETAIL), index]) as page, patch(
                'radar.paper_dates.get_json', return_value={'items': []}) as get, patch(
                'radar.paper_dates.arxiv_match', return_value=False) as arxiv:
            collect_conference(reader, source)
            self.assertEqual(collect_conference(reader, source)[:2], (0, 0))
            self.assertEqual(page.call_count, 3)
            get.assert_called_once()
            arxiv.assert_called_once()
        entry = self.radar.entries()[0]
        self.assertFalse(entry['undated'])
        self.assertEqual(entry['date'], parse_time('2026-02-24T00:00:00+00:00'))
        self.assertIn('2026-05', [d['value'] for d in entry['paper_dates']])
        self.assertIn('2026-02-24', [d['value'] for d in entry['paper_dates']])
        self.assertEqual(self.radar.select([entry]), [])

    def test_crossref_batch_failure_has_a_cooldown(self):
        source = self.setup_sosp()
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(LIST)), patch(
                'radar.paper_dates.get_json', side_effect=requests.Timeout()) as get, patch(
                'radar.paper_dates.arxiv_match', return_value=False):
            collect_conference(reader, source)
            self.assertEqual(get.call_count, 2)
            collect_conference(reader, source)
            self.assertEqual(get.call_count, 2)
        self.assertEqual(len(self.radar.entries()), 1)

    def test_arxiv_dates_keep_formal_date_and_match_authors(self):
        record = parse_index(soup(LIST), conference(parser='sosp'))[0]
        apply_crossref(record, ROW)
        with patch('radar.paper_dates.requests.get', return_value=Mock(status_code=200, content=ATOM.encode())):
            self.assertTrue(arxiv_match(record))
        self.assertTrue(record['published'].startswith('2026-05-18'))
        dates = {d['kind']: d for d in record['paper']['dates']}
        self.assertEqual(dates['preprint']['value'], '2026-04-02')
        self.assertEqual(dates['preprint_updated']['value'], '2026-06-03')
        self.assertEqual(dates['preprint']['source_url'], 'https://arxiv.org/abs/2604.12345')
        with patch('radar.paper_dates.requests.get', return_value=Mock(status_code=200, content=ATOM.replace('Alice One', 'Someone Else').encode())):
            self.assertFalse(arxiv_match(record))

    def test_arxiv_fallback_controls_date_without_faking_publication(self):
        self.radar = self.make_radar([conference('sosp', parser='sosp', enrich_dates=True)])
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(LIST)), patch(
                'radar.paper_dates.get_json', return_value={'items': []}), patch(
                'radar.paper_dates.requests.get', return_value=Mock(status_code=200, content=ATOM.encode())):
            collect_conference(reader, self.radar.sources[0])
        entry = self.radar.entries()[0]
        self.assertIsNone(entry['published'])
        self.assertFalse(entry['undated'])
        self.assertEqual(entry['date'], parse_time('2026-04-02T00:00:00+00:00'))
        self.assertEqual(entry['date_label'], '预印本首次公开日期')

    def test_preprint_does_not_overwrite_formal_date_and_export_has_evidence(self):
        source = self.setup_sosp()
        recent = deepcopy(ROW)
        recent['abstract'] = '<jats:p>Research abstract with GPU scheduling.</jats:p>'
        recent['published-online']['date-parts'] = [[2026, 11, 2]]
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(LIST)), patch(
                'radar.paper_dates.get_json', return_value={'items': [recent]}):
            collect_conference(reader, source)
            entry = self.radar.entries()[0]
            paper = entry['paper']
            remember_date(paper, '2026-11-01', 'preprint', 'https://arxiv.org/abs/2611.12345')
            reader.set_tag(entry['refs'][0], 'radar.paper', paper)
        entry = self.radar.entries()[0]
        self.assertEqual(entry['published'], parse_time('2026-11-02T00:00:00+00:00'))
        self.assertEqual(entry['date'], parse_time('2026-11-01T00:00:00+00:00'))
        self.assess()
        digest = self.radar.digest(NOW.date(), 7)
        self.assertIn('在线发表：2026-11-02', digest)
        self.assertIn('预印本首次公开：2026-11-01', digest)
        self.assertIn('https://arxiv.org/abs/2611.12345', digest)

    def test_ambiguous_crossref_results_are_not_selected(self):
        self.radar = self.make_radar([conference('sosp', parser='sosp', enrich_dates=True)])
        other = deepcopy(ROW)
        other['DOI'] = '10.1145/123.999'
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(LIST)), patch(
                'radar.paper_dates.get_json', return_value={'items': [ROW, other]}), patch(
                'radar.paper_dates.arxiv_match', return_value=False):
            collect_conference(reader, self.radar.sources[0])
        self.assertIsNone(self.radar.entries()[0]['published'])

    def test_rate_limit_pauses_other_conferences_without_losing_records(self):
        self.radar = self.make_radar([conference('one', parser='sosp', enrich_dates=True),
                                      conference('two', parser='sosp', enrich_dates=True)])
        error = requests.HTTPError(response=Mock(status_code=429))
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(LIST)), patch(
                'radar.paper_dates.get_json', return_value={'items': []}), patch(
                'radar.paper_dates.arxiv_match', side_effect=error) as arxiv:
            for source in self.radar.sources:
                new, _, warning = collect_conference(reader, source)
                self.assertEqual(new, 1)
                self.assertIn('24 小时', warning)
            arxiv.assert_called_once()
            self.assertEqual(len(list(reader.get_entries())), 2)

    def test_fallback_limit_rotates_across_unattempted_papers(self):
        self.radar = self.make_radar([conference('sosp', parser='sosp', enrich_dates=True)])
        html = '<ul class="paperlist">' + ''.join(
            f'<li><b>GPU scheduling architecture number {i}</b><em>Alice One</em></li>' for i in range(7)) + '</ul>'
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(html)), patch(
                'radar.paper_dates.get_json', return_value={'items': []}) as get, patch(
                'radar.paper_dates.arxiv_match', return_value=False) as arxiv:
            collect_conference(reader, self.radar.sources[0])
            self.assertEqual((get.call_count, arxiv.call_count), (5, 5))
            collect_conference(reader, self.radar.sources[0])
            self.assertEqual((get.call_count, arxiv.call_count), (7, 7))

    def test_shared_arxiv_spacing(self):
        self.no_arxiv_wait.stop()
        with patch('radar.paper_dates.ARXIV_LAST', 100), patch('radar.paper_dates.time.monotonic', side_effect=[101, 103]), patch(
                'radar.paper_dates.time.sleep') as sleep:
            wait_for_arxiv()
            sleep.assert_called_once_with(2)

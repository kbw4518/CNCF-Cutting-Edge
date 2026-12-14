from datetime import timedelta
import json
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup
import requests

from radar.core import Radar
from radar.papers import collect_conference, mlsys_detail, parse_index, publication_day
from radar.web import create_app
from test_radar import NOW, RadarFixture, source


def conference(id='osdi', parser='usenix', **changes):
    return source(id, kind='conference', parser=parser, venue=id.upper(), year=2026,
                  category='论文', stage='会议论文', **changes)


def soup(html):
    return BeautifulSoup(html, 'html.parser')


USENIX = '''<article class="node-paper"><h2><a href="/presentation/paper">GPU scheduling with fair isolation</a></h2>
<div class="field-name-field-paper-people-text">Alice One, <em>University</em>; Bob Two, <em>Lab</em></div>
<div class="field-name-field-paper-description-long"><p>Abstract with GPU performance.</p><script>secret()</script></div></article>
<article class="node-paper"><h2><a href="/presentation/keynote-a">Opening keynote excluded</a></h2></article>
<article class="node-paper"><h2><a href="/presentation/award">Test of Time Award Presentation</a></h2></article>'''
MLSYS = '''<li class="conference"><a title="paper title" href="/paper-Abstract-Conference.html">GPU scheduling with fair isolation</a><span class="paper-authors">Alice One, Bob Two</span></li>'''
DETAIL = '''<meta name="citation_title" content="GPU scheduling with fair isolation">
<meta name="citation_author" content="One, Alice"><meta name="citation_author" content="Two, Bob">
<meta name="citation_publication_date" content="2026-05-18"><meta name="citation_pdf_url" content="https://main.example.org/paper.pdf">
<div class="paper-abstract">A detailed abstract about GPU scheduling.</div>'''


class PaperTest(RadarFixture):
    def test_scheduler_runs_new_conference_collector_when_due(self):
        self.radar = self.make_radar([conference()])
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch('radar.papers.page', return_value=soup(USENIX)), patch.object(
                self.radar, 'start_collection', side_effect=self.radar.collect) as start:
            self.radar.schedule(stop)
        start.assert_called_once()
        self.assertEqual(self.radar.last_run()['new'], 1)
        self.assertEqual(self.radar.last_run()['personalization']['processed'], 0)
        self.assertEqual(self.radar.last_run()['phase'], 'done')
        self.assertEqual(self.radar.last_run()['total_sources'], 1)
        self.assertEqual(set(self.radar.last_run()['timings']), {'collect', 'evaluate', 'export', 'total'})
        self.assertGreaterEqual(self.radar.source_health()[0]['seconds'], 0)
        self.assertEqual(self.radar.next_run(), NOW + timedelta(hours=4))

    def test_official_parsers_extract_only_papers(self):
        records = parse_index(soup(USENIX), conference())
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['authors'], ['Alice One', 'Bob Two'])
        self.assertNotIn('secret', records[0]['summary'])
        self.assertIsNone(records[0]['published'])
        samples = [
            ('mlsys', MLSYS, False),
            ('eurosys', '<tr><td><a href="https://dl.acm.org/doi/10.1145/123.456">Cloud resource isolation</a></td><td>Alice One (University), Bob Two (Lab)</td></tr>', False),
            ('sosp', '<ul class="paperlist"><li><b>Cloud resource isolation</b><br><em>Alice One (University), Bob Two (Lab)</em></li></ul>', True),
            ('socc', '<li id="paper-2"><div class="ptitle">Cloud resource isolation</div><div class="authors">Alice One (University)</div></li>', True),
        ]
        for parser, html, listed in samples:
            with self.subTest(parser=parser):
                record = parse_index(soup(html), conference(parser=parser))[0]
                self.assertEqual(record['paper']['list_entry'], listed)
                self.assertIsNone(record['published'])
                self.assertTrue(record['authors'])
                if parser == 'eurosys':
                    self.assertEqual(record['paper']['doi'], '10.1145/123.456')
                if parser == 'socc':
                    self.assertTrue(record['url'].endswith('#paper-2'))
        for html in ('<h1>Call for Papers</h1>', '<h1>Verify you are human</h1>'):
            with self.assertRaises(ValueError):
                parse_index(soup(html), conference())

    def test_atc_schedule_uses_proceedings_title_and_skips_keynote(self):
        records = parse_index(soup("""
            <main><table><tr><td><strong>Conference keynote</strong></td></tr>
            <tr><td><strong>UBASE: An AI Search Engine for Trillion-Scale Vector Data Management</strong><br>
            <em>Alice One (University), Bob Two (Lab)</em></td></tr></table></main>
        """), conference(id='atc', parser='atc'))
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]['title'].endswith('at ByteDance'))
        self.assertEqual(records[0]['authors'], ['Alice One', 'Bob Two'])
        self.assertTrue(records[0]['paper']['list_entry'])

    def test_dates_require_an_actual_valid_day(self):
        self.assertIsNone(publication_day('2026'))
        self.assertIsNone(publication_day('2026-05'))
        self.assertEqual(publication_day('2026/05/18'), '2026-05-18T00:00:00+00:00')
        with self.assertRaises(ValueError):
            publication_day('2026-02-30')
        record = parse_index(soup(MLSYS), conference(parser='mlsys'))[0]
        with patch('radar.papers.page', return_value=soup(DETAIL)):
            result = mlsys_detail(record)
        self.assertEqual(result['authors'][0], 'Alice One')
        self.assertTrue(result['published'].startswith('2026-05-18'))
        with patch('radar.papers.page', return_value=soup(DETAIL.replace('GPU scheduling with fair isolation', 'Different paper'))):
            with self.assertRaises(ValueError):
                mlsys_detail(record)

    def test_repeat_collection_preserves_flags_and_first_seen(self):
        self.radar = self.make_radar([conference()])
        with patch('radar.papers.page', side_effect=lambda _: soup(USENIX)):
            first = self.radar.collect()
            item = self.radar.entries()[0]
            with self.radar.reader() as reader:
                reader.set_entry_read(item['refs'][0], True)
                reader.set_entry_important(item['refs'][0], True)
            second = self.radar.collect()
            with patch('radar.papers.page', return_value=soup(USENIX.replace('GPU performance', 'GPU throughput'))):
                updated = self.radar.collect()
        after = self.radar.entries()[0]
        self.assertEqual((first['new'], second['new'], second['modified'], updated['modified']), (1, 0, 0, 1))
        self.assertTrue(after['read'])
        self.assertTrue(after['important'])
        self.assertEqual(item['first_seen'], after['first_seen'])
        self.assertTrue(after['undated'])
        self.assertEqual(self.radar.select([after]), [])

    def test_mlsys_reuses_details_and_retries_partial_failures(self):
        self.radar = self.make_radar([conference(parser='mlsys')])
        source_ = self.radar.sources[0]
        def get(url):
            return soup(MLSYS if url == source_['url'] else DETAIL)
        with self.radar.reader() as reader:
            with patch('radar.papers.page', side_effect=[soup(MLSYS), requests.ConnectionError('offline')]):
                new, modified, warning = collect_conference(reader, source_)
            self.assertEqual(new, 1)
            self.assertIn('下轮重试', warning)
            with patch('radar.papers.page', side_effect=get) as fetch:
                self.assertEqual(collect_conference(reader, source_)[:2], (0, 1))
                self.assertEqual(fetch.call_count, 2)
            with patch('radar.papers.page', side_effect=get) as fetch:
                self.assertEqual(collect_conference(reader, source_), (0, 0, None))
                self.assertEqual(fetch.call_count, 1)

    def test_bad_channel_keeps_history_and_does_not_stop_others(self):
        self.radar = self.make_radar([conference(), conference('fast')])
        with patch('radar.papers.page', side_effect=lambda _: soup(USENIX)):
            self.radar.collect()
        previous = self.radar.source_health()[0]['succeeded']
        with patch('radar.papers.page', side_effect=[soup('<h1>Challenge</h1>'), soup(USENIX)]):
            run = self.radar.collect()
        self.assertEqual((run['ok'], run['failed']), (1, 1))
        self.assertEqual(self.radar.source_health()[0]['succeeded'], previous)
        with self.radar.reader() as reader:
            self.assertEqual(len(list(reader.get_entries())), 2)

    def test_list_papers_share_a_url_without_collapsing(self):
        self.radar = self.make_radar([conference(parser='sosp')])
        html = '<ul class="paperlist"><li><b>GPU isolation architecture</b><em>Alice One</em></li><li><b>Cloud storage architecture</b><em>Bob Two</em></li></ul>'
        with patch('radar.papers.page', return_value=soup(html)):
            self.radar.collect()
        self.assertEqual(len(self.radar.entries()), 2)

    def test_paper_versions_merge_by_title_and_author_across_months(self):
        self.radar = self.make_radar([conference(), source('arxiv', category='论文', stage='预印本')])
        with patch('radar.papers.page', return_value=soup(USENIX)):
            with self.radar.reader() as reader:
                collect_conference(reader, self.radar.sources[0])
        date = NOW - timedelta(days=100)
        self.add('preprint', title='GPU scheduling with fair isolation', published=date,
                 feed=self.radar.sources[1]['url'], authors=[{'name': 'Alice One'}])
        with self.radar.reader() as reader:
            reader.set_entry_important((self.radar.sources[1]['url'], 'preprint'), True)
        items = self.radar.entries()
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item['paper']['venue'], 'OSDI')
        self.assertEqual(item['date'], date)
        self.assertFalse(item['undated'])
        self.assertEqual(len(item['paper_versions']), 2)
        self.assertTrue(item['important'])
        self.add('unrelated', title='GPU scheduling with fair isolation', feed=self.radar.sources[1]['url'], authors=[{'name': 'Someone Else'}])
        self.assertEqual(len(self.radar.entries()), 2)

    def test_richer_abstract_keeps_source_provenance(self):
        self.radar = self.make_radar([conference(parser='sosp'), source('arxiv', category='论文')])
        html = '<ul class="paperlist"><li><b>GPU scheduling with fair isolation</b><em>Alice One</em></li></ul>'
        with self.radar.reader() as reader, patch('radar.papers.page', return_value=soup(html)):
            collect_conference(reader, self.radar.sources[0])
        self.add('preprint', authors=[{'name': 'Alice One'}], title='GPU scheduling with fair isolation', feed=self.radar.sources[1]['url'])
        item = self.radar.entries()[0]
        self.assertEqual(item['summary_source'], 'arxiv')
        self.assertEqual(item['source'], 'osdi')

    def test_arxiv_feed_url_migration_preserves_entries_flags(self):
        previous = self.radar.sources[0]['url']
        self.add('old')
        with self.radar.reader() as reader:
            reader.set_entry_read((previous, 'old'), True)
            reader.set_entry_important((previous, 'old'), True)
        self.radar = self.make_radar([source(url='https://main.example.org/new-query', kind='arxiv', previous_urls=[previous])])
        item = self.radar.entries()[0]
        self.assertTrue(item['read'] and item['important'])
        self.assertEqual(item['feed_url'], self.radar.sources[0]['url'])
        with self.radar.reader() as reader:
            self.assertFalse(reader.get_feed(item['feed_url']).updates_enabled)

    def test_conference_ui_and_health_warning(self):
        self.radar = self.make_radar([conference(parser='sosp')])
        with patch('radar.papers.page', return_value=soup('<ul class="paperlist"><li><b>Cloud scheduling architecture</b><em>Alice One</em></li></ul>')):
            self.radar.collect()
        client = create_app(self.radar).test_client()
        source_page = client.get('/sources?group=conference').get_data(as_text=True)
        self.assertIn('会议论文', source_page)
        self.assertIn('未取得摘要', source_page)
        self.assertIn('失败或待核对详情', source_page)
        response = client.get('/?view=all&type=paper&days=0&scope=all')
        self.assertEqual(response.status_code, 200)
        text = response.get_data(as_text=True)
        self.assertIn('OSDI 2026', text)
        self.assertIn('不进入近期 AI 排名', text)

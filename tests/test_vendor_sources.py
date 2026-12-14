import json
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from test_radar import RadarFixture, source
from radar.model_news import model_event
from radar.vendor_sources import collect_vendor, parse_gemini_notes, parse_page, qwen_articles


DEEPSEEK = '''<article><h2 id="date-2026-11-02">Date: 2026-11-02</h2>
<h3>New inference engine</h3><p>KV cache and serving improvements.</p>
<h2 id="date-2026-10-16">Date: 2026-10-16</h2>
<h3>Agent API</h3><p>Agent workload support.</p></article>'''


class VendorSourcesTest(RadarFixture):
    def web_source(self, parser='deepseek'):
        return source(kind='web', parser=parser, topics=[])

    def test_multiple_gemini_notes_preserve_same_day_entries_and_classify_against_body(self):
        notes = '''## November 19, 2026  {% id="11-19-2026" %}

*   **Genie 4 generally available (GA)**: Released on the Interactions API.
*   **Tool retrieval (Preview)**: Gemini 4 can now search your tool library.
*   **SDK updated**: Added Gemini 4 examples to the Python SDK.
'''
        config = source('gemini-api-notes', kind='web', parser='gemini-notes',
                        model_family='Gemini / Gemma', model_only=True, topics=[])
        self.radar = self.make_radar([config])
        rows = parse_gemini_notes(notes, config['url'])
        self.assertTrue(all(row['url'].endswith('#11-19-2026') for row in rows))
        with self.radar.reader() as reader, patch('radar.vendor_sources.gemini_notes', return_value=rows):
            self.assertEqual(collect_vendor(reader, self.radar.sources[0]), (3, 0))
            self.assertEqual(collect_vendor(reader, self.radar.sources[0]), (0, 0))
        self.assertEqual({item['title']: (event[1] if (event := model_event(item)) else None)
                          for item in self.radar.entries()}, {
            'Genie 4 generally available (GA)': 'API 上线',
            'Tool retrieval (Preview)': '能力更新',
            'SDK updated': None,
        })

    def test_deepseek_labels_model_upgrade_separately_from_the_search_api(self):
        html = '''<article><h2 id="date-2026-10-17">Date: 2026-10-17</h2>
<h3 id="search">Opening up the in-house search API</h3><p>Web search for applications.</p>
<h3 id="flash">DeepSeek-V4.1-Flash-1017 Update</h3>
<p>DeepSeek V4.1 Flash was upgraded and delivers improvements across benchmarks.</p></article>'''
        rows = parse_page(BeautifulSoup(html, 'html.parser'), self.web_source())
        events = [model_event({**row, 'source_id': 'deepseek-news'}) for row in rows]
        self.assertIsNone(events[0])
        self.assertEqual(events[1][1], '能力更新')
        self.assertTrue(rows[1]['url'].endswith('#flash'))

    def test_changelog_dates_and_distinct_items_survive_shared_url_and_repeat_collection(self):
        self.radar = self.make_radar([self.web_source()])
        soup = BeautifulSoup(DEEPSEEK, 'html.parser')
        with self.radar.reader() as reader, patch('radar.vendor_sources.page', return_value=soup):
            self.assertEqual(collect_vendor(reader, self.radar.sources[0]), (2, 0))
            key = (self.radar.sources[0]['url'], '2026-11-02')
            before = reader.get_entry(key).added
            reader.set_entry_read(key, True)
            reader.set_entry_important(key, True)
            self.assertEqual(collect_vendor(reader, self.radar.sources[0]), (0, 0))
            changed = BeautifulSoup(DEEPSEEK.replace('improvements.', 'new improvements.'), 'html.parser')
            with patch('radar.vendor_sources.page', return_value=changed):
                self.assertEqual(collect_vendor(reader, self.radar.sources[0]), (0, 1))
            entry = reader.get_entry(key)
            self.assertTrue(entry.read)
            self.assertTrue(entry.important)
            self.assertEqual(reader.get_tag(key, 'radar.first_seen'), before.isoformat())
        items = self.radar.entries()
        self.assertEqual(len(items), 2)
        self.assertEqual({x['published'].date().isoformat() for x in items}, {'2026-11-02', '2026-10-16'})
        self.assertTrue(all(not x['undated'] for x in items))

    def test_pai_uses_each_feature_date_and_stable_identity_instead_of_table_ids(self):
        html = '''<table><tr><td>发布时间</td><td>功能</td><td>说明</td><td>相关文档</td></tr>
<tr id="old-id"><td>2026-10-30</td><td>EAS KV cache</td><td>Shared cache improves serving.</td><td></td></tr>
<tr><td>2023-03</td><td>Old monthly announcement</td><td>No precise day.</td><td></td></tr>
</table>'''
        a = parse_page(BeautifulSoup(html, 'html.parser'), self.web_source('aliyun-pai'))
        b = parse_page(BeautifulSoup(html.replace('old-id', 'new-id'), 'html.parser'), self.web_source('aliyun-pai'))
        self.assertEqual(a[0]['id'], b[0]['id'])
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]['published'].date().isoformat(), '2026-10-30')
        self.assertEqual(a[0]['summary'], 'Shared cache improves serving.')

    def test_anthropic_fetches_description_once_and_rejects_offsite_links(self):
        self.radar = self.make_radar([self.web_source('anthropic')])
        listing = BeautifulSoup('''<main><article><time>Oct 28, 2026</time>
<h3><a href="/research/agent-runtime">Agent runtime</a></h3></article>
<article><time>Oct 29, 2026</time><h3><a href="https://evil.example/post">ignore</a></h3></article></main>''', 'html.parser')
        detail = BeautifulSoup('<meta name="description" content="Inference scheduling for agent runtimes.">', 'html.parser')
        with self.radar.reader() as reader, patch('radar.vendor_sources.page', side_effect=[listing, detail]) as fetch:
            self.assertEqual(collect_vendor(reader, self.radar.sources[0]), (1, 0))
            self.assertEqual(fetch.call_count, 2)
        with self.radar.reader() as reader, patch('radar.vendor_sources.page', return_value=listing) as fetch:
            self.assertEqual(collect_vendor(reader, self.radar.sources[0]), (0, 0))
            self.assertEqual(fetch.call_count, 1)

    def test_qwen_reads_actual_article_metadata_and_never_fabricates_dates(self):
        payload = {'success': True, 'data': {'articles': [{'id': 'a-b', 'title': 'New Qwen',
            'content': '<meta property="article:published_time" content="2026-10-29T04:00:00+08:00">'
                       '<meta name="description" content="Efficient inference.">'}]}}
        response = Mock(status_code=200, content=b'{}')
        response.json.return_value = payload
        with patch('radar.vendor_sources.requests.Session') as session:
            session.return_value.__enter__.return_value.get.return_value = response
            rows = qwen_articles()
            self.assertEqual(rows[0]['published'].isoformat(), '2026-10-29T04:00:00+08:00')
            self.assertEqual(rows[0]['summary'], 'Efficient inference.')
            payload['data']['articles'][0]['content'] = '<h1>No date</h1>'
            with self.assertRaisesRegex(ValueError, '发布日期'):
                qwen_articles()
            response.json.return_value = {'success': True, 'data': []}
            with self.assertRaisesRegex(ValueError, '有效的公开文章列表'):
                qwen_articles()

    def test_invalid_official_page_records_failure_and_preserves_previous_success(self):
        self.radar = self.make_radar([self.web_source()])
        self.add('existing')
        with self.radar.reader() as reader:
            self.radar.set_health(reader, self.radar.sources[0])
        with patch('radar.vendor_sources.page', return_value=BeautifulSoup('<title>Security Verification</title>', 'html.parser')):
            run = self.radar.collect()
        self.assertEqual(run['failed'], 1)
        self.assertEqual(len(self.radar.entries()), 1)
        self.assertTrue(self.radar.source_health()[0]['succeeded'])
        self.assertIn('未识别', self.radar.source_health()[0]['error'])

    def test_normal_collection_routes_web_source_without_model_calls_and_exports_materials(self):
        self.radar = self.make_radar([self.web_source()])
        with patch('radar.vendor_sources.page', return_value=BeautifulSoup(DEEPSEEK, 'html.parser')), \
                patch('radar.personalization.requests.post') as model:
            run = self.radar.collect()
        self.assertEqual((run['ok'], run['new'], run['failed']), (1, 2, 0))
        model.assert_not_called()
        raw = self.radar.materials_root / 'frontier/main/2026/2026-11/raw.json'
        self.assertEqual(json.loads(raw.read_text(encoding='utf-8'))['count'], 1)

    def test_unknown_web_parser_rejected_before_collection(self):
        with self.assertRaisesRegex(ValueError, '官方网页解析器无效'):
            self.make_radar([self.web_source('unknown')])

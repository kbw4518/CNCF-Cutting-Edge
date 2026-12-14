from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from radar.web import create_app
from radar.paper_library import PaperLibrary, balanced_papers
from test_radar import RadarFixture, source


class HubAndUxTest(RadarFixture):
    def test_paper_recommendations_balance_sources_and_fill_unused_slots(self):
        ranked = [{'id': i, '_period': period} for i, period in enumerate(
            ('arxiv-week', 'arxiv-month', 'arxiv-week', 'arxiv-month', 'year', 'journals', 'year'))]
        self.assertEqual([p['id'] for p in balanced_papers(ranked)], [0, 1, 4, 5, 6])
        self.assertEqual([p['id'] for p in balanced_papers(ranked[:-1])], [0, 1, 2, 4, 5])

    def test_daily_news_selection_caps_single_source_and_backfills(self):
        from radar.hub_web import _select_daily_news
        now = datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)
        recent = now - timedelta(days=1)
        items = [
            {'id': f'aws-{i}', 'source_id': 'aws-ml', 'source': 'AWS', 'date': now - timedelta(days=3),
             'ai': {'score': 90 - i}}
            for i in range(5)
        ] + [
            {'id': 'gcp-1', 'source_id': 'google-cloud', 'source': 'GCP', 'date': now - timedelta(days=3),
             'ai': {'score': 84}},
            {'id': 'cncf-1', 'source_id': 'cncf', 'source': 'CNCF', 'date': now - timedelta(days=3),
             'ai': {'score': 75}},
            {'id': 'cf-1', 'source_id': 'cloudflare-blog', 'source': 'Cloudflare', 'date': now - timedelta(days=3),
             'ai': {'score': 74}},
            {'id': 'fly-1', 'source_id': 'flyio-blog', 'source': 'Fly.io', 'date': now - timedelta(days=3),
             'ai': {'score': 73}},
        ]
        picked = _select_daily_news(items, recent, limit=6, max_per_source=2)
        self.assertEqual([p['id'] for p in picked], ['aws-0', 'aws-1', 'gcp-1', 'cncf-1', 'cf-1', 'fly-1'])
        # Backfills from overflow when fewer than 3 distinct sources exist
        only_aws = items[:5]
        self.assertEqual(len(_select_daily_news(only_aws, recent, limit=5, max_per_source=2)), 5)

    def test_undated_rss_entry_falls_back_to_url_path_date(self):
        src = source('meituan-tech', name='美团技术团队', url='https://tech.meituan.com/feed/', category='厂商')
        radar = self.make_radar([src])
        with radar.reader() as reader:
            reader.add_entry({
                'feed_url': src['url'],
                'id': 'mt-1',
                'link': 'https://tech.meituan.com/2026/12/10/Agent-Ontology-in-meituan.html',
                'title': 'Agent Ontology Practice',
                'summary': 'Production agent ontology architecture.',
            }, overwrite=True)
            reader.add_entry({
                'feed_url': src['url'],
                'id': 'mt-2',
                'link': 'https://tech.meituan.com/about.html',
                'title': 'About Us',
                'summary': 'No date in URL.',
            }, overwrite=True)
        by_id = {e['id']: e for e in radar.entries()}
        self.assertFalse(by_id['mt-1']['undated'])
        self.assertEqual(by_id['mt-1']['date'].astimezone(radar.zone).date().isoformat(), '2026-12-10')
        self.assertEqual(by_id['mt-1']['date_label'], '发布时间（URL 路径日期）')
        self.assertTrue(by_id['mt-2']['undated'])

    def test_legacy_paper_stars_survive_reopening_the_library(self):
        radar = self.make_radar([source('legacy')])
        with radar.paper_library.db() as db:
            db.executemany('INSERT INTO paper_states VALUES (?,?,?)', [
                ('doi:legacy-star', 'star', '2026-12-12T02:00:00+00:00'),
                ('doi:legacy-read', 'read', '2026-12-12T02:00:00+00:00'),
            ])
        library = PaperLibrary(radar)
        self.assertEqual(library.starred_papers(), {'doi:legacy-star'})
        self.assertEqual(library.paper_states(), {'doi:legacy-read': 'read'})
        library.set_paper_state('doi:legacy-star', 'read')
        reopened = PaperLibrary(radar)
        self.assertEqual(reopened.starred_papers(), {'doi:legacy-star'})
        self.assertEqual(reopened.paper_states()['doi:legacy-star'], 'read')

    def test_brief_and_global_search_routes_and_ajax_entry(self):
        src = source('k8s-blog', name='Kubernetes Blog', url='https://kubernetes.io/feed.xml', category='文章')
        radar = self.make_radar([src])
        with radar.reader() as reader:
            reader.add_entry({
                'feed_url': 'https://kubernetes.io/feed.xml',
                'id': 'e1',
                'link': 'https://kubernetes.io/blog/sandbox-warm-pool',
                'title': 'Agent Sandbox Warm Pool on Kubernetes',
                'summary': 'Prewarmed sandboxes cut agent cold-start tail latency.',
            }, overwrite=True)
        app = create_app(radar)
        client = app.test_client()

        brief = client.get('/brief')
        self.assertEqual(brief.status_code, 200)
        self.assertIn('今日必读', brief.get_data(as_text=True))

        search = client.get('/search?q=sandbox')
        self.assertEqual(search.status_code, 200)
        body = search.get_data(as_text=True)
        self.assertIn('Agent Sandbox Warm Pool on Kubernetes', body)
        self.assertIn('技术与开源动态 · 1 条', body)

        # Grab CSRF token from session and test AJAX /entry toggle
        with client.session_transaction() as sess:
            csrf = sess['csrf']
        resp = client.post(
            '/entry',
            data={
                'csrf': csrf,
                'feed_url': 'https://kubernetes.io/feed.xml',
                'id': 'e1',
                'action': 'read',
                'value': '1',
            },
            headers={'X-Requested-With': 'fetch'},
        )
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.data)
        self.assertEqual(payload, {'ok': True, 'action': 'read', 'value': True})

    def test_parallel_evaluate_queue_processes_all_batches(self):
        src = source('k8s-blog', name='Kubernetes Blog', url='https://kubernetes.io/feed.xml', category='文章')
        radar = self.make_radar([src])
        ai = radar.personalizer
        current = ai.load()
        current['settings'].update(enabled=True, base_url='http://127.0.0.1:8000/v1', model='test-model', daily_tokens=500000)
        ai.save(current['profile'], current['settings'])
        config = ai.load()
        queue = [
            {'url': f'https://example.com/{i}', 'title': f'Sandbox paper {i}', 'summary': f'Details {i}',
             'source': 'Blog', 'category': '文章', 'stage': '技术文章'}
            for i in range(6)
        ]

        class FakeResp:
            status_code = 200
            def __init__(self, count):
                self._count = count
            def json(self):
                return {
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 10, 'total_tokens': 20},
                    'choices': [{'message': {'content': json.dumps({
                        'items': [{'id': i, 'score': 80, 'decision': 'read', 'confidence': 'high',
                                   'title': f'中文标题{i}', 'summary': f'要点{i}', 'reason': '相关', 'next_step': '核验'}
                                  for i in range(self._count)]
                    }, ensure_ascii=False)}}],
                }

        def fake_post(url, json=None, **kwargs):
            articles = json['messages'][1]['content']
            import json as _json
            count = len(_json.loads(articles)['articles'])
            return FakeResp(count)

        with patch('radar.personalization.requests.post', side_effect=fake_post):
            res = ai.evaluate_queue(queue, config, ai.status(), batch_size=2, workers=3)
        self.assertEqual(res['status'], 'ok')
        self.assertEqual(res['processed'], 6)

    def test_brief_top_papers_read_and_star_actions(self):
        src = source('k8s-blog', name='Kubernetes Blog', url='https://kubernetes.io/feed.xml', category='文章')
        radar = self.make_radar([src])
        radar.config['paper_library'] = True
        sample_papers = [
            {
                'title': 'Warm Sandbox Scheduling for Serverless Agents',
                'url': 'https://arxiv.org/abs/2601.01234',
                'summary': 'Fast warm pools for agent sandboxes.',
                'sources': ['arXiv'],
                '_period': 'arxiv-week',
                'paper': {'doi': '10.1145/1234567.1234568'},
                'ai': {'score': 92, 'decision': 'read', 'confidence': 'high', 'reason': '高度相关', 'next_step': '核验延迟指标'},
            },
            {
                'title': 'Skipped Low Priority Paper',
                'url': 'https://arxiv.org/abs/2601.09999',
                'summary': 'Should be hidden when skipped.',
                'sources': ['arXiv'],
                '_period': 'arxiv-month',
                'paper': {},
                'ai': {'score': 88, 'decision': 'skim', 'confidence': 'high', 'reason': '可略读', 'next_step': ''},
            },
            *(
                {
                    'title': f'Extra Paper {i}',
                    'url': f'https://arxiv.org/abs/2601.0200{i}',
                    'summary': f'Summary {i}.',
                    'sources': ['arXiv'],
                    '_period': 'arxiv-month',
                    'paper': {},
                    'ai': {'score': 87 - i, 'decision': 'skim', 'confidence': 'high', 'reason': '相关', 'next_step': ''},
                }
                for i in range(4)
            ),
        ]
        app = create_app(radar)
        client = app.test_client()

        now = datetime(2026, 12, 13, 3, tzinfo=timezone.utc)
        with patch('radar.hub_web._collect_papers', return_value=sample_papers), \
                patch('radar.web.utcnow', return_value=now) as clock:
            resp = client.get('/brief')
            self.assertEqual(resp.status_code, 200)
            html = resp.get_data(as_text=True)
            self.assertIn('id="brief-papers-scope"', html)
            self.assertIn('action="/paper-library/state"', html)
            self.assertIn('value="doi:10.1145/1234567.1234568"', html)
            self.assertIn('标为已读', html)
            self.assertIn('☆ 收藏', html)

            with client.session_transaction() as sess:
                csrf = sess['csrf']

            # Star the first paper via AJAX
            star_resp = client.post(
                '/paper-library/state',
                data={'csrf': csrf, 'paper_key': 'doi:10.1145/1234567.1234568', 'state': 'star'},
                headers={'X-Requested-With': 'fetch'},
            )
            self.assertEqual(star_resp.status_code, 200)
            self.assertEqual(json.loads(star_resp.data), {
                'ok': True, 'paper_key': 'doi:10.1145/1234567.1234568', 'reading_state': '', 'starred': True,
            })
            html = client.get('/brief').get_data(as_text=True)
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', html)
            self.assertIn('★ 已收藏', html)
            self.assertNotIn('Extra Paper 3', html)
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', client.get('/saved').get_data(as_text=True))

            # Mark as read via AJAX
            read_resp = client.post(
                '/paper-library/state',
                data={'csrf': csrf, 'paper_key': 'doi:10.1145/1234567.1234568', 'state': 'read'},
                headers={'X-Requested-With': 'fetch'},
            )
            self.assertEqual(read_resp.status_code, 200)
            self.assertEqual(json.loads(read_resp.data), {
                'ok': True, 'paper_key': 'doi:10.1145/1234567.1234568', 'reading_state': 'read', 'starred': True,
            })
            html = client.get('/brief').get_data(as_text=True)
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', html)
            self.assertIn('>已读</button>', html)
            self.assertNotIn('Extra Paper 3', html)
            saved = client.get('/saved').get_data(as_text=True)
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', saved)
            self.assertIn('>已读</button>', saved)
            self.assertIn('★ 已收藏', saved)

            # Skipped papers still qualify for the daily briefing until marked read.
            skip_key = radar.paper_library.paper_state_key(sample_papers[1])
            radar.paper_library.set_paper_state(skip_key, 'skip')
            html = client.get('/brief').get_data(as_text=True)
            self.assertIn('Skipped Low Priority Paper', html)

            paper_key = 'doi:10.1145/1234567.1234568'
            headers = {'X-Requested-With': 'fetch'}
            unstarred = client.post('/paper-library/state', data={
                'csrf': csrf, 'paper_key': paper_key, 'state': 'star', 'value': '0',
            }, headers=headers).get_json()
            self.assertFalse(unstarred['starred'])
            self.assertEqual(unstarred['reading_state'], 'read')
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', client.get('/brief').get_data(as_text=True))
            self.assertNotIn('Warm Sandbox Scheduling for Serverless Agents', client.get('/saved').get_data(as_text=True))
            radar.paper_library.set_paper_state(paper_key, 'star')
            unread = client.post('/paper-library/state', data={
                'csrf': csrf, 'paper_key': paper_key, 'state': 'read', 'value': '0',
            }, headers=headers).get_json()
            self.assertTrue(unread['starred'])
            self.assertEqual(unread['reading_state'], '')
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', client.get('/brief').get_data(as_text=True))
            radar.paper_library.set_paper_state(paper_key, 'star', active=False)
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', client.get('/brief').get_data(as_text=True))

            radar.paper_library.set_paper_state(paper_key, 'read')
            radar.paper_library.set_paper_state(skip_key, 'star')
            radar.paper_library = PaperLibrary(radar)
            with patch('radar.hub_web._collect_papers', return_value=[]) as collect:
                html = client.get('/brief').get_data(as_text=True)
                self.assertIn('Warm Sandbox Scheduling for Serverless Agents', html)
                self.assertNotIn('Extra Paper 3', html)
                collect.assert_not_called()
            clock.return_value = now + timedelta(days=1)
            html = client.get('/brief').get_data(as_text=True)
            self.assertNotIn('Warm Sandbox Scheduling for Serverless Agents', html)
            self.assertNotIn('Skipped Low Priority Paper', html)
            self.assertIn('Extra Paper 3', html)

        # Verify /papers exposes reading-state tabs (including ★ 收藏, 已读, 含已读)
        papers_resp = client.get('/papers')
        self.assertEqual(papers_resp.status_code, 200)
        papers_html = papers_resp.get_data(as_text=True)
        self.assertIn('paper-reading-tabs', papers_html)
        self.assertIn('★ 收藏', papers_html)
        self.assertNotIn('★ 精读', papers_html)
        self.assertIn('reading=read', papers_html)
        self.assertIn('reading=all', papers_html)

        # Star a paper and a news entry, then verify /saved aggregates both
        with radar.reader() as reader:
            reader.add_entry({
                'feed_url': 'https://kubernetes.io/feed.xml',
                'id': 'saved-news-1',
                'link': 'https://kubernetes.io/blog/saved-post',
                'title': 'Saved Kubernetes Architecture Note',
                'summary': 'Important architecture note.',
            }, overwrite=True)
            reader.set_entry_important(('https://kubernetes.io/feed.xml', 'saved-news-1'), True)
        radar.paper_library.set_paper_state('doi:10.1145/1234567.1234568', 'star')
        with patch('radar.hub_web._collect_papers', return_value=sample_papers):
            saved_resp = client.get('/saved')
            self.assertEqual(saved_resp.status_code, 200)
            saved_html = saved_resp.get_data(as_text=True)
            self.assertIn('我的收藏', saved_html)
            self.assertIn('Saved Kubernetes Architecture Note', saved_html)
            self.assertIn('Warm Sandbox Scheduling for Serverless Agents', saved_html)

    def test_brief_auto_hides_yesterday_read_and_prioritizes_fresh_items(self):
        src = source('k8s-blog', name='Kubernetes Blog', url='https://kubernetes.io/feed.xml', category='文章')
        radar = self.make_radar([src])
        radar.config['paper_library'] = True
        now = datetime(2026, 12, 12, 3, 0, tzinfo=timezone.utc)  # 11:00 Asia/Shanghai
        yesterday_read = now - timedelta(days=1)
        today_read = now - timedelta(hours=1)

        fake_entries = [
            {
                'id': 'n-read-yesterday', 'feed_url': src['url'], 'url': 'https://example.com/n1',
                'title': 'Read Yesterday News', 'summary': 's', 'source': 'Blog', 'category': '文章',
                'date': now - timedelta(hours=2), 'read': True, 'read_modified': yesterday_read,
                'important': False, 'ai': {'score': 98, 'decision': 'read', 'confidence': 'high', 'title': '昨日已读动态', 'summary': 's'},
            },
            {
                'id': 'n-read-today', 'feed_url': src['url'], 'url': 'https://example.com/n2',
                'title': 'Read Today News', 'summary': 's', 'source': 'Blog', 'category': '文章',
                'date': now - timedelta(hours=3), 'read': True, 'read_modified': today_read,
                'important': False, 'ai': {'score': 80, 'decision': 'read', 'confidence': 'high', 'title': '今日已读动态', 'summary': 's'},
            },
            {
                'id': 'n-recent', 'feed_url': src['url'], 'url': 'https://example.com/n3',
                'title': 'Fresh Today News', 'summary': 's', 'source': 'Blog A', 'category': '文章',
                'date': now - timedelta(hours=4), 'read': False, 'read_modified': None,
                'important': False, 'ai': {'score': 88, 'decision': 'read', 'confidence': 'high', 'title': '今日最新动态', 'summary': 's'},
            },
            {
                'id': 'n-older-within-week', 'feed_url': src['url'], 'url': 'https://example.com/n4',
                'title': 'Four Days Ago News', 'summary': 's', 'source': 'Blog B', 'category': '文章',
                'date': now - timedelta(days=4), 'read': False, 'read_modified': None,
                'important': False, 'ai': {'score': 92, 'decision': 'read', 'confidence': 'high', 'title': '四天前未读回补动态', 'summary': 's'},
            },
            {
                'id': 'n-recent-low', 'feed_url': src['url'], 'url': 'https://example.com/n6',
                'title': 'Fresh Low Score News', 'summary': 's', 'source': 'Blog C', 'category': '文章',
                'date': now - timedelta(hours=1), 'read': False, 'read_modified': None,
                'important': False, 'ai': {'score': 62, 'decision': 'skim', 'confidence': 'high', 'title': '今日低分动态', 'summary': 's'},
            },
            {
                'id': 'n-too-old', 'feed_url': src['url'], 'url': 'https://example.com/n5',
                'title': 'Eight Days Ago News', 'summary': 's', 'source': 'Blog', 'category': '文章',
                'date': now - timedelta(days=8), 'read': False, 'read_modified': None,
                'important': False, 'ai': {'score': 99, 'decision': 'read', 'confidence': 'high', 'title': '超一周旧动态', 'summary': 's'},
            },
        ]

        sample_papers = [
            {
                'title': 'Read Yesterday Paper', 'url': 'https://arxiv.org/abs/2612.00001',
                'summary': 's', 'sources': ['arXiv'], 'paper': {'doi': '10.1/old-read'},
                'date': (now - timedelta(days=2)).isoformat(), '_period': 'arxiv-week',
                'ai': {'score': 99, 'decision': 'read', 'confidence': 'high', 'reason': 'r', 'next_step': ''},
            },
            {
                'title': 'Read Today Paper', 'url': 'https://arxiv.org/abs/2612.00002',
                'summary': 's', 'sources': ['arXiv'], 'paper': {'doi': '10.1/today-read'},
                'date': (now - timedelta(days=2)).isoformat(), '_period': 'arxiv-week',
                'ai': {'score': 91, 'decision': 'read', 'confidence': 'high', 'reason': 'r', 'next_step': ''},
            },
            {
                'title': 'Fresh High Score Paper', 'url': 'https://arxiv.org/abs/2612.00003',
                'summary': 's', 'sources': ['arXiv'], 'paper': {'doi': '10.1/fresh-88'},
                'date': (now - timedelta(days=3)).isoformat(), '_period': 'arxiv-week',
                'ai': {'score': 88, 'decision': 'read', 'confidence': 'high', 'reason': 'r', 'next_step': ''},
            },
            {
                'title': 'Older Conference Paper 90', 'url': 'https://example.com/conf-90',
                'summary': 's', 'sources': ['OSDI'], 'paper': {'doi': '10.1/conf-90'},
                'date': (now - timedelta(days=90)).isoformat(), '_period': 'year',
                'ai': {'score': 90, 'decision': 'read', 'confidence': 'high', 'reason': 'r', 'next_step': ''},
            },
        ]
        # Seed paper read states with explicit timestamps (yesterday vs today)
        with radar.paper_library.db() as db:
            db.execute('INSERT OR REPLACE INTO paper_states VALUES(?,?,?)',
                       ('doi:10.1/old-read', 'read', yesterday_read.isoformat()))
            db.execute('INSERT OR REPLACE INTO paper_states VALUES(?,?,?)',
                       ('doi:10.1/today-read', 'read', today_read.isoformat()))

        app = create_app(radar)
        client = app.test_client()
        with patch('radar.hub_web.utcnow', return_value=now), \
             patch('radar.web.utcnow', return_value=now), \
             patch.object(radar, 'entries', return_value=fake_entries), \
             patch('radar.hub_web._collect_papers', return_value=sample_papers):
            html = client.get('/brief').get_data(as_text=True)

        # News assertions
        self.assertNotIn('昨日已读动态', html)
        self.assertNotIn('超一周旧动态', html)
        self.assertIn('今日已读动态', html)
        self.assertIn('今日最新动态', html)
        self.assertIn('四天前未读回补动态', html)
        # Recent 2-day item (88 + 8 = 96) ranks ahead of 4-day-old backfill (92),
        # while a low-score recent item (62 + 8 = 70) does not jump ahead of 92.
        self.assertLess(html.index('今日最新动态'), html.index('四天前未读回补动态'))
        self.assertLess(html.index('四天前未读回补动态'), html.index('今日低分动态'))

        # Paper assertions
        self.assertNotIn('Read Yesterday Paper', html)
        self.assertNotIn('Read Today Paper', html)
        self.assertIn('Fresh High Score Paper', html)
        self.assertIn('Older Conference Paper 90', html)
        # Recent 88 (+4=92) ranks ahead of 90-day-old 90 (+0=90)
        self.assertLess(html.index('Fresh High Score Paper'), html.index('Older Conference Paper 90'))

    def test_scoped_ai_errors_and_sidebar_alert_badges(self):
        from radar.cloud_conferences import CloudConferences
        src = source('k8s-blog', name='Kubernetes Blog', url='https://kubernetes.io/feed.xml', category='文章')
        radar = self.make_radar([src])
        cc_config = self.root / 'cloud-conferences.json'
        cc_config.write_text(json.dumps({
            'events': [{
                'id': 'kubecon-2026', 'name': 'KubeCon 2026', 'start': '2026-11-10', 'end': '2026-11-13',
                'city': 'Salt Lake City', 'region': 'North America', 'zone': 'UTC', 'url': 'https://example.com/kubecon',
            }],
        }), encoding='utf-8')
        radar.cloud_conferences = CloudConferences(radar)
        radar.cloud_conferences.report.write_text(json.dumps({'status': 'error', 'processed': 5}), encoding='utf-8')

        # Record an OK overview call followed by a failed cloud-conference HTTP 429 call
        with radar.personalizer.db() as db:
            db.execute(
                'INSERT INTO calls(day,started,keys,items,charged,input_tokens,output_tokens,status,message,seconds) VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('2026-12-12', '2026-12-12T02:30:00+00:00', '["abcdef123456"]', 5, 1000, 800, 200, 'ok', '', 2.0),
            )
            db.execute(
                'INSERT INTO calls(day,started,keys,items,charged,input_tokens,output_tokens,status,message,seconds) VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('2026-12-12', '2026-12-12T02:35:00+00:00', '["cloud-conference:abc"]', 5, 1000, None, None, 'error',
                 '模型接口返回 HTTP 429；请检查地址、密钥、模型和额度。', 1.0),
            )

        app = create_app(radar)
        client = app.test_client()

        # Research Hot Ranking (/) must NOT show cloud-conference's 429 error
        hot_html = client.get('/').get_data(as_text=True)
        self.assertNotIn('class="notice warning ranking-error"', hot_html)
        # Sidebar link for cloud_conferences gets the alert dot, overview does not
        self.assertIn('href="/cloud-conferences" title="模型接口返回 HTTP 429', hot_html)
        self.assertIn('class="nav-alert-dot"', hot_html)

        # Cloud Conferences page MUST show the 429 error banner and retry button
        cc_html = client.get('/cloud-conferences').get_data(as_text=True)
        self.assertIn('云原生会议研究排序失败：模型接口返回 HTTP 429', cc_html)
        self.assertIn('重试研究排序', cc_html)

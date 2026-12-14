from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from radar.ranking_history import RankingHistory, editions
from radar.web import create_app
from test_radar import RadarFixture, NOW, source

SETTINGS = {'daily_since': '2026-11-02', 'week_since': '2026-10-26', 'month_since': '2026-10-01'}
ZONE = ZoneInfo('Asia/Shanghai')


class RankingHistoryTest(RadarFixture):
    def setUp(self):
        super().setUp()
        self.radar.config['ranking_schedule'] = dict(SETTINGS)
        self.radar.ranking_history = self.history = RankingHistory(self.radar)
        self.client = create_app(self.radar).test_client()
        for target in ('radar.web.utcnow', 'radar.personalization.utcnow'):
            clock = patch(target, return_value=NOW)
            clock.start()
            self.addCleanup(clock.stop)

    def test_calendar_limits_cross_month_week_and_refresh_boundary(self):
        weeks = editions(7, NOW, ZONE, SETTINGS)
        self.assertEqual([p['key'] for p in weeks], ['2026-11-02', '2026-10-26'])
        self.assertEqual(weeks[1]['end'].date().isoformat(), '2026-11-02')
        months = editions(30, NOW, ZONE, SETTINGS)
        self.assertEqual([p['key'] for p in months], ['2026-11-01', '2026-10-01'])
        october = months[1]
        self.assertEqual((october['end'] - october['start']).days, 31)
        self.assertEqual(october['due'].strftime('%Y-%m-%d %H:%M'), '2026-10-31 23:59')
        self.assertFalse(editions(30, october['due'] - timedelta(seconds=1), ZONE, SETTINGS)[0]['closed'])
        self.assertTrue(editions(30, october['due'], ZONE, SETTINGS)[0]['closed'])
        self.assertEqual(editions(7, weeks[0]['due'], ZONE, SETTINGS)[0]['due'].weekday(), 6)
        with self.assertRaises(ValueError):
            self.history.resolve(7, '2026-10-19', NOW)
        with self.assertRaises(ValueError):
            self.history.resolve(30, '2026-09-01', NOW)

    def test_entire_calendar_month_included_and_snapshot_survives_profile_edit(self):
        self.add('oct-first', published=datetime(2026, 10, 1, tzinfo=ZONE))
        self.add('oct-last', published=datetime(2026, 10, 31, 23, 58, tzinfo=ZONE))
        self.add('nov-first', published=datetime(2026, 11, 1, tzinfo=ZONE))
        self.assess({'oct-first': 95, 'oct-last': 80, 'nov-first': 99})
        edition, _ = self.history.resolve(30, '2026-10-01', NOW)
        saved = self.history.view(edition, self.radar.entries(), NOW, persist=True)
        self.assertEqual(saved['state'], 'published')
        self.assertTrue(saved['rebuilt'])
        self.assertEqual(saved['coverage'], {'eligible': 2, 'evaluated': 2, 'pending': 0})
        board = next(b for b in self.history.boards(saved, edition, NOW) if b['id'] == 'updates')
        self.assertEqual([e['id'] for e in board['ranking']], ['oct-first', 'oct-last'])
        self.assertEqual(len(self.history.load(edition)['entries']), 2)
        config = self.radar.personalizer.load()
        config['profile']['goal'] = 'A different research topic'
        self.radar.personalizer.save(**config)
        again = self.history.view(edition, [], NOW + timedelta(days=1), persist=True)
        self.assertEqual(again['created'], saved['created'])
        self.assertEqual(again['coverage']['evaluated'], 2)
        page = BeautifulSoup(self.client.get('/?days=30&edition=2026-10-01').data, 'html.parser')
        self.assertEqual(len(page.select('.hot-item')), 2)
        self.assertIn('2026年10月', page.get_text())
        self.assertIn('已归档', page.select_one('.edition-state').get_text())
        exported = self.client.get(page.select_one('.export-ranking')['href']).get_data(as_text=True)
        self.assertIn('oct-first', exported)
        self.assertNotIn('nov-first', exported)
        self.assertIn('2026-10-31', exported)

    def test_calendar_views_date_navigation_and_invalid_periods_never_call_ai(self):
        self.add('today')
        self.assess()
        with patch('radar.personalization.requests.post') as model:
            for days, label in ((1, '日榜'), (7, '周榜'), (30, '月榜')):
                page = BeautifulSoup(self.client.get(f'/?days={days}').data, 'html.parser')
                self.assertEqual([a.get_text() for a in page.select('[aria-label="时间范围"] a')], ['日榜', '周榜', '月榜'])
                self.assertEqual(page.select_one('[aria-current=true]').get_text(), label)
                self.assertIn('2026', page.select_one('#ranking-edition').get_text())
                self.assertEqual(len(page.select('.hot-item')), 1)
                browse = page.select_one('.hot-board-subheading a')
                self.assertIn('edition=', browse['href'])
                self.assertEqual(self.client.get(browse['href']).status_code, 200)
                self.assertIn('edition=', page.select_one('.export-ranking')['href'])
            for path in ('/?days=7&edition=2026-10-19', '/?days=30&edition=2026-09-01',
                         '/digest.md?days=30&edition=2026-09-01', '/?days=1&edition=2027-01-01'):
                self.assertEqual(self.client.get(path).status_code, 400)
            model.assert_not_called()

    def test_model_news_uses_calendar_and_ecosystem_without_ai(self):
        self.radar = self.make_radar([
            source('claude', model_family='Claude', model_only=True),
            source('deepseek-news', ecosystem='国内生态'),
        ])
        self.radar.config['ranking_schedule'] = SETTINGS
        self.radar.ranking_history = RankingHistory(self.radar)
        client = create_app(self.radar).test_client()
        self.add('claude-launch', title='Introducing Claude Opus 5')
        self.add('partner', title='Claude partnership announcement')
        self.add('deepseek-launch', title='DeepSeek V5 Release', published=NOW-timedelta(days=1),
                 feed=self.radar.sources[1]['url'])
        with patch('radar.personalization.requests.post') as model:
            daily = BeautifulSoup(client.get('/?days=1&board=models').data, 'html.parser')
            self.assertEqual(len(daily.select('#models .hot-item')), 1)
            self.assertIn('Claude Opus 5', daily.select_one('#models').get_text())
            self.assertNotIn('partnership', daily.select_one('#models').get_text())
            self.assertIn('deepseek-launch', client.get('/digest.md?days=30').get_data(as_text=True))
            domestic = BeautifulSoup(client.get('/?days=30&ecosystem=国内生态&board=models').data, 'html.parser')
            self.assertEqual(len(domestic.select('#models .hot-item')), 1)
            self.assertIn('DeepSeek V5', domestic.select_one('#models').get_text())
            self.assertIsNone(domestic.select_one('#updates'))
            self.assertIsNone(domestic.select_one('.ranking-update'))
            self.assertEqual(domestic.select_one('.board-navigation [aria-current=page]').get_text(), '模型动态榜')
            self.assertEqual(domestic.select_one('.edition-selector input[name=board]')['value'], 'models')
            self.assertIn('board=models', domestic.select_one('[aria-label="时间范围"] a')['href'])
            model.assert_not_called()
        candidates = self.radar.personalizer.candidates(self.radar.entries(), self.radar.personalizer.load())
        self.assertEqual([e['id'] for e in candidates['selected']], ['deepseek-launch'])

    def test_historical_candidates_ignore_today_age_but_preserve_actual_usage_day(self):
        self.add('old-month', published=datetime(2026, 10, 1, tzinfo=ZONE))
        self.add('this-month', published=datetime(2026, 11, 1, tzinfo=ZONE))
        edition, _ = self.history.resolve(30, '2026-10-01', NOW)
        ai = self.radar.personalizer
        cfg = ai.load()
        with ai.db() as db:
            db.execute('INSERT INTO calls(day,started,keys,items,charged,status) VALUES(?,?,?,?,?,?)',
                       ('2026-11-02', NOW.isoformat(), '[]', 1, 0, 'ok'))
        preview = ai.candidates(self.radar.entries(), cfg, ranking_period=edition, days=30)
        self.assertEqual([p['id'] for p in preview['selected']], ['old-month'])
        key = ai.key(preview['selected'][0], cfg)
        with ai.db() as db:
            db.execute('UPDATE calls SET keys=?', ('["' + key + '"]',))
        self.assertEqual(ai.candidates(self.radar.entries(), cfg, ranking_period=edition, days=30)['selected'], [])

    def test_waiting_period_is_not_published_until_every_candidate_is_evaluated(self):
        self.add('lastweek', published=NOW - timedelta(days=2))
        edition, _ = self.history.resolve(7, '2026-10-26', NOW)
        data = self.history.view(edition, self.radar.entries(), NOW, persist=True)
        self.assertEqual(data['state'], 'waiting')
        self.assess()
        self.history.refresh(NOW)
        self.assertEqual(self.history.load(edition)['state'], 'published')

    def test_model_archive_depends_on_source_check_not_tech_assessment(self):
        self.radar = self.make_radar([source('openai-news'), source('tech')])
        self.radar.config['ranking_schedule'] = {**SETTINGS, 'daily_since': '2026-11-01'}
        history = RankingHistory(self.radar)
        stamp = NOW - timedelta(days=1)
        self.add('release', title='Introducing GPT\u20116.3 Astra', published=stamp)
        self.add('unassessed', published=stamp, feed=self.radar.sources[1]['url'])
        day, _ = history.resolve(1, '2026-11-01', NOW)
        entries = self.radar.entries()
        self.assertEqual(history.view(day, entries, NOW)['state'], 'waiting')
        self.assertEqual(history.model_view(day, entries, NOW)['state'], 'waiting')
        with self.radar.reader() as reader:
            self.radar.set_health(reader, self.radar.sources[0])
        history.model_view(day, entries, NOW, health=self.radar.source_health(), persist=True)
        saved = history.load(day, paper_scope='models')
        self.assertEqual(saved['state'], 'published')
        self.assertEqual([e['title'] for e in saved['entries']], ['Introducing GPT\u20116.3 Astra'])
        self.assertEqual(history.view(day, entries, NOW)['state'], 'waiting')

    def test_due_evaluation_reports_budget_and_leaves_the_edition_pending(self):
        self.add('lastweek', published=NOW - timedelta(days=2))
        with patch.object(self.radar.personalizer, 'run', return_value={'status': 'budget', 'processed': 0}) as run:
            self.assertEqual(self.history.evaluate_due(NOW), {'status': 'budget', 'processed': 0})
            self.assertFalse(self.history.running.is_set())
            self.assertEqual(run.call_count, 1)
            edition = run.call_args.kwargs['ranking_period']
            self.assertEqual(edition['key'], '2026-10-26')
            self.assertEqual(self.history.load(edition)['state'], 'waiting')
        self.history.running.set()
        self.assertFalse(self.radar.start_collection())

    def test_closed_editions_are_archived_from_cache_without_new_requests(self):
        sunday = datetime(2026, 11, 8, 23, 59, tzinfo=ZONE)
        self.add('sunday', published=sunday - timedelta(hours=1))
        self.assess()
        with patch('radar.core.utcnow', return_value=sunday), patch.object(self.radar, 'collect') as collect, \
                patch.object(self.radar.personalizer, 'run') as model:
            self.assertEqual(self.history.evaluate_due(sunday), {'status': 'ok', 'processed': 0})
            collect.assert_not_called()
            model.assert_not_called()
        week, _ = self.history.resolve(7, '2026-11-02', sunday)
        day, _ = self.history.resolve(1, '2026-11-08', sunday)
        self.assertEqual(self.history.load(week)['state'], 'published')
        self.assertEqual(self.history.load(day)['coverage']['evaluated'], 1)

    def test_historical_export_date_and_post_target_the_same_edition(self):
        self.add('old', published=datetime(2026, 10, 1, tzinfo=ZONE))
        page = BeautifulSoup(self.client.get('/?days=30&edition=2026-10-01').data, 'html.parser')
        self.assertEqual(page.select_one('.ranking-update input[name=edition]')['value'], '2026-10-01')
        token = page.select_one('.ranking-update input[name=csrf]')['value']
        with patch.object(self.radar.personalizer, 'start') as start:
            response = self.client.post('/personalization/run', data={
                'csrf': token, 'days': 30, 'edition': '2026-10-01', 'return_to': 'ranking'})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(start.call_args.kwargs['ranking_period']['key'], '2026-10-01')
        exported = self.client.get('/digest.md?days=30&date=2026-10-15').get_data(as_text=True)
        self.assertIn('2026年10月', exported)
        self.assertEqual(self.client.get('/digest.md?days=30&date=2026-09-30').status_code, 400)

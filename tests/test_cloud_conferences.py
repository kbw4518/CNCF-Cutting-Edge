from datetime import datetime, timezone
import json
from pathlib import Path
from unittest.mock import Mock, patch

from radar.cloud_conferences import CloudConferences, parse_program, read_json
from radar.cloud_conference_discovery import CALENDAR
from radar.cloud_conference_web import guide_groups
from radar.personalization import PROFILE
from radar.web import create_app
from test_radar import RadarFixture


class CloudConferencesTest(RadarFixture):
    def setUp(self):
        super().setUp()
        source = Path(__file__).resolve().parents[1] / 'cloud-conferences.json'
        destination = self.radar.config_path.parent / source.name
        destination.write_bytes(source.read_bytes())
        self.archive = self.radar.cloud_conferences = CloudConferences(self.radar)
        self.event = self.archive.events['agntcon-cn-2026']
        self.url = self.event['programs']['主会']
        self.raw = {'all': {'sessions': [
            {'id': str(i), 'title': title, 'startsAt': f'2026-09-0{day}T09:00:00',
             'endsAt': f'2026-09-0{day}T10:00:00', 'isServiceSession': False,
             'roomId': 1, 'speakers': [], 'categoryItems': [], 'questionAnswers': [
                 {'questionId': 5, 'answerValue': 'https://sessionize.com/download/sample.pdf~d.pdf'}]}
            for i, day, title in [(1, 6, 'Durable agent workflows with Cadence'), (2, 7, 'Image pipelines')]
        ], 'speakers': [], 'rooms': [], 'categories': [],
            'questions': [{'id': 5, 'question': 'Presentation Slides'}]},
            'grid': [{'date': f'2026-09-0{day}', 'rooms': [{'sessions': [{'id': str(i)}]}]}
                     for i, day in [(1, 6), (2, 7)]]}

    def html(self):
        return '<script type="application/json" class="sched-data">' + json.dumps(self.raw) + '</script>'

    def test_archive_rejects_incomplete_grid_and_preserves_prior_agenda(self):
        with patch.object(self.archive, 'state', return_value='past'), patch.object(self.archive, 'enrich'):
            with patch('radar.cloud_conferences.collect_page', return_value=self.html()):
                result = self.archive.refresh(self.event['id'])
            self.assertEqual(result['status'], 'ok')
            self.raw['grid'].pop()
            with patch('radar.cloud_conferences.collect_page', return_value=self.html()):
                result = self.archive.refresh(self.event['id'])
            self.assertEqual(result['status'], 'partial')
        saved = read_json(self.archive.archive, {})[self.event['id']]['主会']
        self.assertEqual(len(saved['rows']), 2)
        self.assertIn('网格', saved['error'])

    def test_agenda_keeps_unrelated_sessions_and_ranking_opens_original(self):
        with patch.object(self.archive, 'state', return_value='past'), patch.object(self.archive, 'enrich'):
            with patch('radar.cloud_conferences.collect_page', return_value=self.html()):
                self.archive.refresh(self.event['id'])
        client = create_app(self.radar).test_client()
        page = '/cloud-conferences/' + self.event['id']
        guide = client.get(page).data
        self.assertIn('研究导览'.encode(), guide)
        self.assertIn(b'Durable agent workflows with Cadence', guide)
        self.assertNotIn(b'Image pipelines', guide)
        self.assertIn(b'Image pipelines', client.get(page + '?view=agenda').data)
        ranked = client.get(page + '?view=ranking').data
        self.assertNotIn(b'Image pipelines', ranked)
        self.assertIn(b'session=1#session-1', ranked)
        one = client.get(page + '?session=1').data
        self.assertIn(b'id="session-1"', one)
        self.assertNotIn(b'Image pipelines', one)

    def test_rule_tags_use_the_selected_profile(self):
        talk = parse_program(self.html(), self.url, self.event, '主会')[0]
        self.assertEqual(self.archive.rule(talk, {'profile': PROFILE})[1], ['Agent 长任务与故障恢复'])
        self.assertEqual(self.archive.rule(talk, {'profile': {**PROFILE, 'topics': []}}), (0, []))

    def test_guide_limits_representative_talks_and_deduplicates_across_topics(self):
        ranked = [{'row': {'id': i}, 'topics': tags} for i, tags in enumerate(
            [('a', 'b'), ('a', 'b'), ('a',), ('a',), ('b',)])]
        groups = guide_groups(ranked, ['a', 'b', 'c'])
        self.assertEqual([group['count'] for group in groups], [4, 3])
        self.assertEqual([[d['row']['id'] for d in group['items']] for group in groups], [[0, 2], [1, 4]])

    def test_monday_discovery_is_local_idempotent_and_groups_colocated_events(self):
        items = [
            ('KubeCon + CloudNativeCon Europe', 'kubecon-cloudnativecon-europe/'),
            ('ArgoCon Europe', 'kubecon-cloudnativecon-europe/co-located-events/argocon/'),
        ]
        payload = {'@type': 'ItemList', 'numberOfItems': 2, 'itemListElement': [
            {'item': {'name': name, 'url': 'https://events.linuxfoundation.org/' + path,
                      'startDate': '2027-03-15', 'endDate': '2027-03-15',
                      'location': {'@type': 'Place', 'address': {'addressLocality': 'Barcelona',
                                                                  'addressCountry': 'Spain'}}}}
            for name, path in items]}
        response = '<script type="application/ld+json">' + json.dumps(payload) + '</script>'
        # 16:00 Sunday UTC is midnight Monday in Beijing.
        with (
            patch('radar.cloud_conferences.utcnow') as now,
            patch('radar.cloud_conferences.collect_page', return_value=response) as fetch,
        ):
            now.return_value = datetime(2026, 11, 29, 15, 59, tzinfo=timezone.utc)
            self.assertEqual(self.archive.refresh(automatic=True, snapshots={})['discovery']['status'], 'skipped')
            now.return_value = datetime(2026, 11, 29, 16, tzinfo=timezone.utc)
            result = self.archive.refresh(automatic=True, snapshots={})['discovery']
            self.assertEqual((result['added'], result['found']), (1, 2))
            self.assertEqual(self.archive.refresh(automatic=True, snapshots={})['discovery']['status'], 'skipped')
        fetch.assert_called_once_with(CALENDAR, 4_000_000)
        child = next(item for item in self.archive.events.values() if item['name'] == 'ArgoCon Europe')
        self.assertEqual(child['parent_id'], 'kubecon-eu-2027')
        client = create_app(self.radar).test_client()
        detail = client.get('/cloud-conferences/' + child['id'] + '?from_region=欧洲')
        self.assertIn('返回会议时间线'.encode(), detail.data)
        self.assertIn(b'expand=kubecon-eu-2027#kubecon-eu-2027', detail.data)
        self.assertIn(b'from_region=', detail.data)

    def test_discovers_official_schedule_and_loads_its_sessions(self):
        event = self.archive.configured[self.event['id']]
        event.pop('programs')
        home = event['url']

        def fetch(url, *args):
            if url == home:
                return '<main><a href="program/schedule/">Schedule</a></main>'
            self.assertEqual(url, self.url)
            return self.html()

        with patch('radar.cloud_conferences.collect_page', side_effect=fetch), patch.object(self.archive, 'enrich'):
            result = self.archive.refresh(event['id'])
        self.assertEqual(result['errors'], 0)
        rows = next(e['rows'] for e in self.archive.read() if e['id'] == event['id'])
        self.assertEqual(len(rows), 2)

    def test_model_screen_and_review_share_cache_and_resume(self):
        with patch.object(self.archive, 'state', return_value='past'), patch.object(self.archive, 'enrich'):
            with patch('radar.cloud_conferences.collect_page', return_value=self.html()):
                self.archive.refresh(self.event['id'])
        ai = self.archive.ai
        config = ai.load()
        config['settings'].update(enabled=True, base_url='http://localhost:9999', model='test')
        ai.save(**config)

        def model_response(_url, **kwargs):
            items = json.loads(kwargs['json']['messages'][1]['content'])['items']
            rows = [{'id': item['id'], 'score': 85, 'decision': 'read', 'confidence': 'high',
                     'title': '状态恢复', 'summary': '摘要', 'reason': '检查点', 'next_step': '注入故障'}
                    for item in items]
            return Mock(status_code=200, json=lambda: {'choices': [
                {'message': {'content': json.dumps({'items': rows})}}]})

        with patch('radar.personalization.requests.post', side_effect=model_response) as post:
            self.assertEqual(self.archive.rank(False, self.event['id'])['processed'], 4)
            self.assertEqual(post.call_count, 2)
            self.assertEqual(self.archive.rank(False, self.event['id'])['processed'], 0)
            self.assertEqual(post.call_count, 2)

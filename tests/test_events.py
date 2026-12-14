from datetime import datetime
import json
from unittest.mock import patch
from types import SimpleNamespace

from bs4 import BeautifulSoup
import requests

from radar.events import EventCollector, ZONE, event_facets, event_from_schema, fee_info, hdx_event, normalize, schemas, stamp, ticket_fields, tencent_event, reactor_event, segmentfault_event, huodongjia_event, bagevent_event
from radar.web import create_app
from test_radar import RadarFixture

NOW = datetime(2026, 11, 9, 12, tzinfo=ZONE)
SOURCE = {'id': 'community', 'name': '社区', 'url': 'https://events.example.org/',
          'parser': 'jsonld', 'detail_pattern': '^/event/', 'enabled': True, 'authority': 100}


def row(**changes):
    return {'title': 'Kubernetes AI Agent Meetup', 'start': '2026-11-14T14:00:00+08:00',
            'end': '2026-11-14T17:00:00+08:00', 'venue': '北京海淀 · 开发者中心',
            'mode': 'offline', 'url': 'https://events.example.org/event/one',
            'description': '开源 AI Agent 技术交流', 'text': '面向开发者与研究生。\n需提前报名并通过审核。',
            'organizer': '开源社区', 'tickets': [], 'registration_url': '', 'fee_text': '', 'deadline': '', 'status': '', **changes}


class EventParsingTest(RadarFixture):

    def test_ai_and_agent_can_border_chinese_but_not_an_english_word(self):
        for title in ('AI数据大会', 'Agent开发实战营'):
            self.assertIsNotNone(normalize(row(title=title, description=''), SOURCE, NOW)[0])
        for title in ('Chair design', 'Paid trading systems'):
            self.assertEqual(normalize(row(title=title, description=''), SOURCE, NOW)[1], '与 CNCF、开源、Agent、AI 无明确关联')


    def test_huodongjia_preserves_ticket_conditions_and_ignores_other_fields(self):
        data = {'event_name': 'AI Agent Meetup', 'begin_time': '2026-11-14 09:00:00',
                'end_time': '2026-11-14 17:00:00', 'city_name': '北京', 'venue_name': '海淀开发者中心',
                'description': '<p>仅限会员，需审核</p>', 'organizer': {'name': '主办方'},
                'tickets': [{'name': '会员票', 'price': 0, 'description': '仅限已付费会员'},
                            {'name': '普通票', 'price': 399}], 'user': {'token': 'do-not-store'}}
        soup = BeautifulSoup('<script id="__NEXT_DATA__">' + json.dumps({'props': {'pageProps': {'initialData': data}}}) + '</script>', 'html.parser')
        parsed = huodongjia_event(soup, SOURCE['url'])
        event = normalize(parsed, SOURCE, NOW)[0]
        self.assertEqual(event['fee'], 'mixed')
        self.assertTrue(event['restricted'])
        self.assertEqual(stamp(event['start']).hour, 9)
        self.assertNotIn('do-not-store', json.dumps(parsed))
        with self.assertRaisesRegex(ValueError, '公开活动数据'):
            huodongjia_event(BeautifulSoup('<h1>加载中</h1>', 'html.parser'), SOURCE['url'])

    def test_bagevent_uses_explicit_event_range_and_own_price_not_footer(self):
        html = '<div class="information"><div class="name">AI 数据大会</div><div class="price">￥399 起</div></div><div name="event_time">时间 2026-12-31 09:00 ~ 2027-01-01 17:30</div><div name="event_location">地址 北京海淀</div><footer>免费发布活动</footer>'
        parsed = bagevent_event(BeautifulSoup(html, 'html.parser'), SOURCE['url'])
        self.assertEqual(parsed['end'], '2027-01-01T17:30:00+08:00')
        self.assertEqual(normalize(parsed, SOURCE, NOW)[0]['fee'], 'paid')
        html = html.replace('￥399 起', '').replace('2026-12-31 09:00 ~ 2027-01-01 17:30', '2026-11-14')
        parsed = bagevent_event(BeautifulSoup(html, 'html.parser'), SOURCE['url'])
        self.assertEqual(parsed['start'], '2026-11-14')
        self.assertEqual(normalize(parsed, SOURCE, NOW)[0]['fee'], 'unknown')
        with self.assertRaisesRegex(ValueError, '活动时间'):
            bagevent_event(BeautifulSoup(html.replace('2026-11-14', '敬请期待'), 'html.parser'), SOURCE['url'])

    def test_tencent_allowlist_keeps_sold_out_and_student_eligibility_separate(self):
        data = {'session': {'token': 'private-do-not-store'}, 'userIp': 'private-ip', 'detail': {
            'type': 1, 'signUpCount': 50, 'basicInfo': {'title': 'AI 开发者沙龙',
            'beginTime': 1795239000, 'endTime': 1795253400, 'cityName': '北京',
            'intro': '欢迎计算机相关专业的在校学生。', 'customPlace': '审核通过后通知'}}}
        soup = BeautifulSoup('<script>window.$render(' + json.dumps(data) + ');</script><button>报名已满</button>', 'html.parser')
        event = normalize(tencent_event(soup, SOURCE['url']), SOURCE, NOW)[0]
        self.assertEqual(event['registration_status'], '报名已满')
        self.assertTrue(event['restricted'])
        self.assertTrue(event_facets(event)['student_friendly'])
        self.assertIsNone(event['capacity'])
        self.assertEqual(event['fee'], 'unknown')
        self.assertNotIn('private', json.dumps(event))

    def test_reactor_requires_real_beijing_venue_and_in_person_format(self):
        item = {'id': '1', 'title': 'AI Agent Workshop', 'description': 'Open source',
                'startDateTimeUtc': '2026-11-14T06:00:00Z', 'endDateTimeUtc': '2026-11-14T09:00:00Z',
                'location': 'Beijing', 'hasInPersonSession': True, 'formats': ['In person'],
                'prerequisites': '自带电脑，面向学生', 'isRegistrable': False}
        event = normalize(reactor_event(item), SOURCE, NOW)[0]
        self.assertEqual(stamp(event['start']).hour, 14)
        self.assertEqual(event['registration_status'], '当前不可报名')
        self.assertEqual(event['fee'], 'unknown')
        self.assertIn('自带电脑', event['requirements'][0])
        self.assertIsNone(reactor_event(dict(item, location='Shanghai')))
        self.assertEqual(normalize(reactor_event(dict(item, hasInPersonSession=False, formats=['Livestream'])), SOURCE, NOW)[1], '纯线上活动')

    def test_segmentfault_uses_list_year_and_event_time_not_publication_date(self):
        soup = BeautifulSoup('<h1>AI Meetup 北京</h1><div>12 月 31 日 周四 22:00 —— 1 月 1 日 周五 01:00 线下活动 北京</div><h2>活动介绍</h2><article class="fmt">开源交流</article><p>发布于 2026-12-20</p>', 'html.parser')
        event = segmentfault_event(soup, SOURCE['url'], '2026-12-31T22:00:00+08:00')
        self.assertEqual(event['end'], '2027-01-01T01:00:00+08:00')
        self.assertEqual(event['description'], '开源交流')
        self.assertEqual(event.get('fee_text'), '')

    def test_event_format_and_company_do_not_imply_free_admission_or_student_access(self):
        event = normalize(row(title='腾讯 AI 精英班', description='闭门课程，需要资质审核'), SOURCE, NOW)[0]
        facets = event_facets(event)
        self.assertEqual(facets['event_kind'], 'workshop')
        self.assertIn('tencent', facets['companies'])
        self.assertFalse(facets['student_friendly'])
        self.assertEqual(event['fee'], 'unknown')
        event = normalize(row(capacity='100'), SOURCE, NOW)[0]
        self.assertIsNone(event['capacity'])
        self.assertEqual(event_facets(row(title='AI Meetup', description='交流大会心得'))['event_kind'], 'meetup')
        self.assertEqual(event_facets(row(title='AI Fireside Chat'))['event_kind'], 'meetup')

    def test_membership_purchase_is_not_the_event_admission_price(self):
        tickets = ticket_fields([{'Title': '铁磁会员年费', 'Price': 9999},
                                 {'Title': '铁磁会员报名（会员年费9999）', 'Price': 0},
                                 {'Title': '普通票', 'Price': 399}])
        self.assertEqual(tickets[0]['kind'], 'membership')
        self.assertEqual(tickets[1]['kind'], 'admission')
        self.assertEqual(fee_info(tickets)[0], 'mixed')
        self.assertIn('399', fee_info(tickets)[1])
        self.assertNotIn('9999', fee_info(tickets)[1])

    def test_technical_code_review_does_not_imply_registration_review(self):
        event, _ = normalize(row(text='学习审核代码和编排智能体。\n从基础设施到应用。'), SOURCE, NOW)
        self.assertFalse(event['restricted'])
        self.assertEqual(event['requirements'], [])

    def test_online_tickets_and_conflicting_body_date_are_flagged(self):
        event, _ = normalize(row(text='活动时间：2026年10月17日', description='活动时间：2026年10月17日',
                                 tickets=ticket_fields([{'Title': '线上票', 'Price': 0}, {'Title': '线下票', 'Price': 199}])), SOURCE, NOW)
        self.assertEqual(len(event['notes']), 2)
        self.assertIn('线下票', event['notes'][0])
        self.assertIn('不一致', event['notes'][1])

    def test_requirements_include_text_after_a_heading_and_ignore_deadline_as_event_date(self):
        event, _ = normalize(row(text='面向人群：\n**AI 开发者和研究生**\n报名截止日期：2026年11月10日',
                                 description='报名截止日期：2026年11月10日'), SOURCE, NOW)
        self.assertEqual(event['requirements'][0], '面向人群：AI 开发者和研究生')
        self.assertEqual(event['notes'], [])

    def test_bad_end_date_is_rejected_instead_of_crashing_source(self):
        self.assertEqual(normalize(row(end='invalid'), SOURCE, NOW)[1], '缺少可靠标题或日期')

    def test_mixed_activity_dates_are_not_claimed_to_be_the_offline_session(self):
        event, _ = normalize(row(mode='hybrid'), SOURCE, NOW)
        self.assertIn('整体活动周期', event['notes'][0])

    def test_zero_price_restricted_tickets_do_not_make_a_mixed_event_free(self):
        tickets = ticket_fields([{'Title': '在读博士专享', 'Price': 0, 'Description': '仅限在读博士，需审核'},
                                 {'Title': '普通票', 'Price': 399}])
        self.assertEqual(fee_info(tickets)[0], 'mixed')
        event, _ = normalize(row(tickets=tickets), SOURCE, NOW)
        self.assertTrue(event['restricted'])
        self.assertEqual(event['fee'], 'mixed')
        self.assertIn('条件票', event['fee_label'])
        self.assertIn('仅限在读博士，需审核', event['requirements'])

    def test_missing_fee_is_unknown_and_membership_only_zero_ticket_keeps_conditions(self):
        self.assertEqual(fee_info([])[0], 'unknown')
        event, _ = normalize(row(tickets=ticket_fields([{'Title': '会员专享', 'Price': 0, 'Description': '仅限付费会员'}])), SOURCE, NOW)
        self.assertEqual(event['fee'], 'free')
        self.assertTrue(event['restricted'])
        self.assertIn('仅限付费会员', event['requirements'])

    def test_beijing_is_checked_from_venue_not_an_organizers_description(self):
        for changes, reason in [({'venue': '上海浦东', 'description': '北京社区主办 AI'}, '地点未确认是北京'),
                                ({'mode': 'https://schema.org/OnlineEventAttendanceMode'}, '纯线上活动'),
                                ({'start': ''}, '缺少可靠标题或日期'),
                                ({'title': '周末游园', 'description': '绘画与音乐'}, '与 CNCF、开源、Agent、AI 无明确关联')]:
            with self.subTest(changes=changes):
                self.assertEqual(normalize(row(**changes), SOURCE, NOW), (None, reason))

    def test_date_only_end_covers_whole_day_and_deadline_is_not_event_end(self):
        event, _ = normalize(row(start='2026-11-09', end='2026-11-09', deadline='2026-11-08T23:59'), SOURCE, NOW)
        self.assertEqual(event['registration_status'], '报名已截止')
        self.assertGreater(stamp(event['end'], end=True), NOW)
        self.assertEqual(stamp('/Date(1794636000000)/').hour, 14)

    def test_nested_graph_is_read_and_jsonld_does_not_invent_zero_price(self):
        node = {'@type': 'Event', 'name': 'AI Agent', 'startDate': '2026-11-14',
                'location': {'name': '北京', 'address': {'streetAddress': '海淀区科技中心'}},
                'offers': {'url': 'https://events.example.org/signup'}}
        soup = BeautifulSoup('<main><h1>AI Agent</h1><p>需审核</p></main><script type="application/ld+json">' + json.dumps({'@graph': [node]}) + '</script>', 'html.parser')
        event = event_from_schema(next(n for n in schemas(soup) if n.get('@type') == 'Event'), soup, 'https://events.example.org/event/1')
        normalized, _ = normalize(event, SOURCE, NOW)
        self.assertEqual(normalized['fee'], 'unknown')
        self.assertIn('海淀区', normalized['venue'])

    def test_hdx_only_decodes_allowlisted_activity_and_ticket_variables(self):
        data = {'Title': 'AI Agent 沙龙', 'Start': '/Date(1794636000000)/',
                'End': '/Date(1794650400000)/', 'City': '北京', 'Address': '科技中心', 'Token': 'do-not-store'}
        html = '<meta name="keywords" content="线下活动"><script>var ativityJson = ' + json.dumps(data) + '; var currentUser = {"Phone":"private-do-not-store"};var eventTicketsJson = [{"Title":"普通票","Price":99,"Description":"需审核"}];</script>'
        event = hdx_event(BeautifulSoup(html, 'html.parser'), 'https://www.huodongxing.com/event/123')
        self.assertNotIn('do-not-store', json.dumps(event))
        self.assertEqual(event['tickets'][0]['price'], '99')
        self.assertEqual(event['mode'], 'offline')


class EventCollectorTest(RadarFixture):

    def test_new_platform_directory_filters_city_and_does_not_accept_an_app_shell(self):
        collector = self.setup_events()
        for parser, path in [('huodongjia', '/event-123.html'), ('bagevent', '/event/123')]:
            source = dict(SOURCE, parser=parser)
            html = '<a href="https://events.example.org' + path + '?tracking=1">北京 AI 活动</a><a href="' + path + '">北京 AI 活动</a><a href="' + path.replace('123','456') + '">上海 AI 活动</a>'
            # Activity Home uses queryless links; Bagevent also uses tracking links.
            with patch.object(collector, 'fetch', return_value=BeautifulSoup(html, 'html.parser')), patch.object(collector, 'detail', return_value=row()) as detail:
                rows, listed, errors, note = collector.source_rows(source)
            self.assertEqual(listed, 1)
            self.assertEqual(len(rows), 1)
            detail.assert_called_once_with('https://events.example.org' + path, source)
            with patch.object(collector, 'fetch', return_value=BeautifulSoup('<main>加载中</main>', 'html.parser')):
                with self.assertRaisesRegex(ValueError, '目录结构变化'):
                    collector.source_rows(source)

    def test_meetup_reads_full_public_requirements_without_inventing_free_price(self):
        collector = self.setup_events()
        schema = {'@type': 'Event', 'name': 'AI Meetup', 'startDate': '2026-11-14',
                  'location': {'name': 'Beijing'}, 'description': '短摘要'}
        props = {'props': {'pageProps': {'event': {'description': '报名要求：需要带一个实际项目 demo', 'feeSettings': None, 'token': 'do-not-store'}}}}
        html = '<script type="application/ld+json">' + json.dumps(schema) + '</script><script id="__NEXT_DATA__">' + json.dumps(props) + '</script>'
        url = 'https://www.meetup.com/group/events/123/'
        with patch.object(collector, 'fetch', return_value=BeautifulSoup(html, 'html.parser')):
            parsed = collector.detail(url, dict(SOURCE, url=url))
        event = normalize(parsed, SOURCE, NOW)[0]
        self.assertEqual(event['fee'], 'unknown')
        self.assertIn('实际项目', event['requirements'][0])
        self.assertEqual(event['registration_url'], url)
        self.assertNotIn('do-not-store', json.dumps(parsed))

    def test_wechat_config_is_ignored_and_retired_routes_are_removed(self):
        (self.root / 'wechat-search.json').write_text('{"enabled":true}', encoding='utf-8')
        self.setup_events()
        client = create_app(self.radar).test_client()
        self.assertNotIn('公众号活动搜索', client.get('/events').get_data(as_text=True))
        self.assertEqual(client.get('/events/wechat').status_code, 404)
        with client.session_transaction() as session:
            csrf = session['csrf']
        for path in ('/events/wechat/settings', '/events/wechat/import'):
            self.assertEqual(client.post(path, data={'csrf': csrf}).status_code, 404)
        self.assertFalse(hasattr(self.radar.events, 'wechat'))

    def test_reactor_reads_all_pages_and_does_not_save_unrelated_locations(self):
        collector = self.setup_events()
        source = dict(SOURCE, parser='reactor', url='https://events.example.org/api/events')
        item = {'id': '1', 'title': 'AI Agent', 'location': 'London', 'description': '',
                'startDateTimeUtc': '2026-11-14T06:00:00Z', 'endDateTimeUtc': '2026-11-14T09:00:00Z'}
        first = {'items': [item], 'totalPages': 2, 'totalItems': 2, 'currentPage': 1}
        second = {**first, 'items': [item, dict(item, id='2', location='Beijing', hasInPersonSession=True)], 'currentPage': 2}
        with patch.object(collector, 'fetch', side_effect=[first, second]) as fetch:
            rows, listed, errors, note = collector.source_rows(source)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(listed, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(errors, [])
        self.assertIn('2 页', note)
        with patch.object(collector, 'fetch', side_effect=[first, dict(second, currentPage=1)]):
            with self.assertRaisesRegex(ValueError, '分页'):
                collector.source_rows(source)
        with patch.object(collector, 'fetch', side_effect=[first, dict(second, items=[item])]):
            with self.assertRaisesRegex(ValueError, '不完整'):
                collector.source_rows(source)

    def test_channels_are_grouped_and_retired_links_are_not_manual_tasks(self):
        collector = self.setup_events()
        collector.config['sources'] += [dict(SOURCE, id='manual', enabled=False), dict(SOURCE, id='retired', enabled=False, retired=True)]
        event = normalize(row(title='AI 开发者沙龙', description='欢迎在校学生，腾讯技术交流', registration_state='报名已满'), SOURCE, NOW)[0]
        collector.path.write_text(json.dumps({'finished': NOW.isoformat(), 'status': 'ok', 'sources': {
            'community': {'status': 'ok', 'events': [event]}}}), encoding='utf-8')
        with patch('radar.core.utcnow', return_value=NOW):
            view = collector.view()
        self.assertEqual(len(view['channel_groups']['automatic']), 1)
        self.assertEqual(len(view['channel_groups']['manual']), 1)
        self.assertEqual(view['events'][0]['registration_status'], '报名已满')
        self.assertTrue(view['events'][0]['student_friendly'])
        client = create_app(self.radar).test_client()
        self.assertIn('AI 开发者沙龙', client.get('/events?kind=small&company=tencent&access=student').get_data(as_text=True))
        self.assertNotIn('AI 开发者沙龙', client.get('/events?kind=conference').get_data(as_text=True))
        self.assertEqual(client.get('/events?company=bad').status_code, 400)

    def setup_events(self):
        (self.root / 'event-sources.json').write_text(json.dumps({'sources': [SOURCE]}), encoding='utf-8')
        self.radar.events = EventCollector(self.radar)
        return self.radar.events

    def test_channel_names_link_to_homepage_in_one_directory(self):
        collector = self.setup_events()
        collector.config['sources'] = [
            dict(SOURCE, id='auto', name='自动渠道', url='https://events.example.org/api/events', page_url='https://events.example.org/'),
            dict(SOURCE, id='manual', name='人工渠道', enabled=False, url='https://manual.example.org/events'),
            dict(SOURCE, id='pending', name='待检查渠道', url='https://pending.example.org/events')]
        collector.path.write_text(json.dumps({'sources': {'auto': {'status': 'ok'}}, 'finished': '', 'status': 'ok'}), encoding='utf-8')
        page = BeautifulSoup(create_app(self.radar).test_client().get('/events').get_data(as_text=True), 'html.parser')
        self.assertIsNone(page.select_one('.event-channel-overview'))
        for source in collector.config['sources']:
            link = page.select_one('#channel-' + source['id'] + ' summary a')
            self.assertEqual(link.get_text(strip=True), source['name'])
            self.assertEqual(link['href'], source.get('page_url', source['url']))
            self.assertEqual(link['target'], '_blank')
            self.assertIn('noopener', link['rel'])

    def test_bilingual_listing_merges_matching_venue_and_times_in_different_zones(self):
        collector = self.setup_events()
        a = normalize(row(title='Agentic DB Day · 北京 — 数据库交流',
                          venue='北京开发者中心，二楼', organizer='开源社区数据库组'), SOURCE, NOW)[0]
        b = normalize(row(title='数据库交流：Agentic DB Day 北京站', start='2026-11-14T06:00:00Z',
                          end='2026-11-14T09:00:00Z', venue='北京市北京开发者中心', organizer='开源社区',
                          url='https://events.example.org/event/two', registration_url='https://events.example.org/register'), SOURCE, NOW)[0]
        with patch.object(collector, 'load', return_value={'sources': {'a': {'events': [a]}, 'b': {'events': [b]}},
                                                          'finished': '', 'status': 'ok'}):
            event, = collector.view()['events']
        self.assertEqual(len(event['sources']), 2)
        self.assertEqual(event['registration_url'], b['registration_url'])
        self.assertFalse(any('其他渠道时间不同' in note for note in event['notes']))

    def test_collection_retains_previous_records_on_network_failure_and_records_counts(self):
        collector = self.setup_events()
        with patch.object(collector, 'source_rows', return_value=([row(), row(venue='上海')], 2, [], '目录当前页')), patch('radar.core.utcnow', return_value=NOW):
            result = collector.collect()
        self.assertEqual(result['status'], 'ok')
        state = collector.load()['sources']['community']
        self.assertEqual(state['accepted'], 1)
        self.assertEqual(state['rejected'], {'地点未确认是北京': 1})
        self.assertTrue((self.root / 'materials/frontier/beijing-events/community/2026/11/raw.json').exists())
        with patch.object(collector, 'source_rows', side_effect=requests.Timeout('network failed')):
            self.assertEqual(collector.collect()['status'], 'partial')
        state = collector.load()['sources']['community']
        self.assertTrue(state['events'][0]['stale'])
        self.assertEqual(state['status'], 'error')

    def test_duplicate_merge_prefers_official_time_and_records_fee_source(self):
        collector = self.setup_events()
        first = normalize(row(title='2026 DevFest Beijing'), SOURCE, NOW)[0]
        other = normalize(row(title='2026 北京 DevFest', start='2026-11-14T14:30:00+08:00',
                              tickets=ticket_fields([{'Title': '免费票', 'Price': 0}]),
                              url='https://aggregator.example.org/event/one'), dict(SOURCE, id='aggregate', name='聚合站', authority=50), NOW)[0]
        collector.path.write_text(json.dumps({'finished': NOW.isoformat(), 'status': 'ok', 'sources': {
            'community': {'events': [first]}, 'aggregate': {'events': [other]}}}), encoding='utf-8')
        with patch('radar.core.utcnow', return_value=NOW):
            view = collector.view()
        self.assertEqual(len(view['events']), 1)
        event = view['events'][0]
        self.assertEqual(event['start'], first['start'])
        self.assertEqual(event['fee'], 'free')
        self.assertEqual(event['fee_source'], other['url'])
        self.assertTrue(event['notes'])

    def test_page_is_local_only_filters_unknown_fees_and_has_csrf_protection(self):
        collector = self.setup_events()
        event = normalize(row(), SOURCE, NOW)[0]
        collector.path.write_text(json.dumps({'finished': NOW.isoformat(), 'status': 'ok', 'sources': {
            'community': {'events': [event]}}}), encoding='utf-8')
        client = create_app(self.radar).test_client()
        with patch.object(collector, 'fetch') as fetch, patch('radar.personalization.requests.post') as model:
            response = client.get('/events?fee=unknown')
            self.assertEqual(response.status_code, 200)
            self.assertIn('Kubernetes AI Agent Meetup', response.get_data(as_text=True))
            self.assertNotIn('Kubernetes AI Agent Meetup', client.get('/events?fee=free').get_data(as_text=True))
            fetch.assert_not_called()
            model.assert_not_called()
        self.assertEqual(client.get('/events?scope=bad').status_code, 400)
        self.assertEqual(client.post('/events/collect').status_code, 403)
        with client.session_transaction() as session:
            token = session['csrf']
        with patch.object(collector, 'start', return_value=True) as start:
            self.assertEqual(client.post('/events/collect', data={'csrf': token}).status_code, 303)
            start.assert_called_once()

    def test_disabled_feature_hides_navigation_and_returns_404(self):
        client = create_app(self.radar).test_client()
        self.assertEqual(client.get('/events').status_code, 404)
        self.assertNotIn('北京活动', client.get('/').get_data(as_text=True))

    def test_deadline_and_end_status_update_without_another_network_fetch(self):
        collector = self.setup_events()
        event = normalize(row(deadline='2026-11-10T18:00:00+08:00'), SOURCE, NOW)[0]
        collector.path.write_text(json.dumps({'finished': NOW.isoformat(), 'status': 'ok', 'sources': {
            'community': {'events': [event]}}}), encoding='utf-8')
        with patch('radar.core.utcnow', return_value=NOW.replace(day=11)):
            self.assertEqual(collector.view()['events'][0]['registration_status'], '报名已截止')
        with patch('radar.core.utcnow', return_value=NOW.replace(day=15)):
            self.assertEqual(collector.view()['events'][0]['registration_status'], '已结束')

    def test_public_url_redirects_cannot_escape_verified_hosts(self):
        collector = self.setup_events()
        with patch('radar.events.requests.Session') as session:
            session.return_value.__enter__.return_value.get.return_value.is_redirect = True
            session.return_value.__enter__.return_value.get.return_value.headers = {'Location': 'http://127.0.0.1/private'}
            with self.assertRaisesRegex(ValueError, '超出已核验渠道'):
                collector.fetch(SOURCE['url'], SOURCE)

    def test_platform_verification_page_is_reported_without_following_it(self):
        collector = self.setup_events()
        with patch('radar.events.requests.Session') as session:
            get = session.return_value.__enter__.return_value.get
            get.return_value.is_redirect = True
            get.return_value.headers = {'Location': 'https://verify.huodongxing.com/gt3'}
            with self.assertRaisesRegex(ValueError, '人机验证'):
                collector.fetch(SOURCE['url'], SOURCE)
            self.assertEqual(get.call_count, 1)

    def test_main_daily_pipeline_includes_events_without_replacing_paper_or_news_steps(self):
        collector = self.setup_events()
        with self.radar.reader() as reader:
            reader.disable_feed_updates(self.radar.sources[0]['url'])
        with patch.object(type(reader), 'update_feeds_iter', return_value=[SimpleNamespace(url=self.radar.sources[0]['url'], value=None)]), patch.object(collector, 'collect', return_value={'status': 'partial', 'events': 4}) as collect, patch.object(self.radar.personalizer, 'run', return_value={'status': 'ok', 'processed': 0}) as model:
            result = self.radar.collect()
        collect.assert_called_once_with(inside_collection=True)
        model.assert_called_once()
        self.assertEqual(result['events']['events'], 4)
        self.assertEqual(result['status'], 'partial')

import json
from unittest.mock import patch

from bs4 import BeautifulSoup
import requests

from radar.events import EventCollector
from radar.event_search import collect_search, search_results
from radar.web import create_app
from test_events import NOW, SOURCE
from test_radar import RadarFixture


def page(title='北京 Agent 沙龙报名', url='https://mp.weixin.qq.com/s?mid=1'):
    return BeautifulSoup(f'''<article class="result-card"><a data-log='{{"linkid":"source"}}' href="{url}">社区 · 5天前</a><a data-log='{{"linkid":"title"}}' href="{url}">{title}</a><p>北京 AI 线下交流，具体费用见原文。</p></article>''','html.parser')


class EventSearchTest(RadarFixture):
    def setup_search(self):
        source=dict(SOURCE, id='qq-search',parser='qq_search', url='https://so.qq.com/isearch', page_url='https://so.qq.com/ihome', coverage='只发现线索')
        (self.root/'event-sources.json').write_text(json.dumps({'sources':[source]}),encoding='utf-8')
        self.radar.events=EventCollector(self.radar)
        return self.radar.events, source

    def test_search_result_boundaries_and_verification_are_not_empty_success(self):
        self.assertEqual(len(search_results(page())),1)
        self.assertEqual(search_results(BeautifulSoup('未找到相关结果','html.parser')),[])
        for text in ('请登录', '环境异常 请完成安全验证', '<div id="root"></div>'):
            with self.assertRaises(ValueError):
                search_results(BeautifulSoup(text,'html.parser'))
        with self.assertRaises(ValueError):
            search_results(page(url='javascript:alert(1)'))

    def test_search_collects_leads_without_creating_events_or_requesting_article(self):
        collector,source=self.setup_search()
        with patch.object(collector,'fetch',return_value=page()) as fetch, patch('radar.event_search.time.sleep'), patch('radar.core.utcnow',return_value=NOW):
            result=collector.collect()
            collector.collect()
        self.assertEqual(fetch.call_count,2)
        for call in fetch.call_args_list:
            self.assertTrue(call.args[0].startswith('https://so.qq.com/isearch?'))
            self.assertIn('tab=weixin_article',call.args[0])
        state=collector.load()['sources']['qq-search']
        self.assertEqual(result['status'],'ok')
        self.assertEqual(state['events'],[])
        self.assertEqual(state['accepted'],0)
        self.assertEqual(len(state['leads']),1)
        self.assertTrue((self.root/'materials/frontier/beijing-events/qq-search/2026/11/raw.json').exists())
        with patch('radar.core.utcnow',return_value=NOW), patch.object(collector,'fetch') as fetch:
            response=create_app(self.radar).test_client().get('/events')
            fetch.assert_not_called()
        html=BeautifulSoup(response.get_data(as_text=True),'html.parser')
        self.assertIn('搜索发现 · 待核验',html.get_text())
        self.assertEqual(len(html.select('.event-card')),0)
        self.assertEqual(html.select_one('.event-search-leads h3 a')['href'],'https://mp.weixin.qq.com/s?mid=1')

    def test_recap_is_preserved_in_raw_search_results_but_not_shown_as_lead(self):
        collector,source=self.setup_search()
        with patch.object(collector,'fetch',return_value=page(title='北京 Agent 沙龙圆满落幕')), patch('radar.event_search.time.sleep'):
            result=collect_search(collector,source,NOW,{})
        self.assertFalse(result['leads'])
        self.assertEqual(len(result['search_results']),2)
        self.assertEqual(result['rejected'],{'回顾或非活动招募':1})

    def test_http_access_limit_is_not_retried_over_a_different_connection(self):
        collector,source=self.setup_search()
        for code in (401,403,429):
            with self.subTest(status=code), patch('radar.events.requests.Session') as session:
                response=session.return_value.__enter__.return_value.get.return_value
                response.is_redirect=False
                error_response=requests.Response();error_response.status_code=code
                response.raise_for_status.side_effect=requests.HTTPError(response=error_response)
                with self.assertRaises(requests.HTTPError):
                    collector.fetch(source['url'],source)
                self.assertEqual(session.call_count,1)

    def test_failure_keeps_old_leads_marks_them_stale_and_cools_down_for_the_day(self):
        collector,source=self.setup_search()
        with patch.object(collector,'fetch',return_value=page()), patch('radar.event_search.time.sleep'), patch('radar.core.utcnow',return_value=NOW):
            collector.collect()
        tomorrow=NOW.replace(day=NOW.day+1)
        with patch.object(collector,'fetch',side_effect=requests.Timeout('network timeout')) as fetch, patch('radar.core.utcnow',return_value=tomorrow):
            self.assertEqual(collector.collect()['status'],'partial')
            collector.collect()
            self.assertEqual(fetch.call_count,1)
            self.assertTrue(collector.view()['search_leads'][0]['stale'])

    def test_first_search_verification_stops_before_second_query(self):
        collector,source=self.setup_search()
        with patch.object(collector,'fetch',return_value=BeautifulSoup('验证码 安全验证','html.parser')) as fetch:
            with self.assertRaises(ValueError):
                collect_search(collector,source,NOW,{})
        self.assertEqual(fetch.call_count,1)

    def test_recent_announcement_with_missing_city_is_a_lead_but_older_articles_are_raw_only(self):
        collector,source=self.setup_search()
        recent=page(title='活动预告 Agent Session')
        recent.select_one('p').string='AI 成本优化交流，11月14日。'
        recent.select_one('a[data-log]').string='社区 5天前'
        with patch.object(collector,'fetch',return_value=recent), patch('radar.event_search.time.sleep'):
            result=collect_search(collector,source,NOW,{})
        self.assertFalse(result['leads'][0]['beijing_mentioned'])
        recent.select_one('a[data-log]').string='社区 3月前'
        with patch.object(collector,'fetch',return_value=recent), patch('radar.event_search.time.sleep'):
            result=collect_search(collector,source,NOW,{})
        self.assertEqual(result['leads'],[])
        self.assertEqual(result['rejected'],{'搜索标注为较早文章':1})

    def test_expired_title_and_event_search_tool_are_not_current_event_leads(self):
        collector,source=self.setup_search()
        for title in ('10/24 北京 Agent 沙龙', '国内的 AI 活动，现在有工具每天替你收集了'):
            with self.subTest(title=title), patch.object(collector,'fetch',return_value=page(title=title)), patch('radar.event_search.time.sleep'):
                result=collect_search(collector,source,NOW,{})
            self.assertFalse(result['leads'])
            self.assertTrue(result['search_results'])

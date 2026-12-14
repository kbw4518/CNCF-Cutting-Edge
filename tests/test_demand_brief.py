import json
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from radar.demand_brief import PROMPTS, THEMES, _select_diverse_deep_candidates, candidate_reason
from radar.demands import DemandCollector
from radar.web import create_app
from test_demands import SOURCE, row
from test_radar import RadarFixture, NOW

RUMOR_SOURCE = {
    'id': 'hn-pain-comments',
    'name': 'Hacker News 一线评论',
    'kind': 'hn',
    'signal_tier': 'rumor',
    'scope': 'core',
    'ecosystem': '社区风向',
    'url': 'https://news.ycombinator.com/',
    'endpoint': 'https://hn.algolia.com/api/v1/search_by_date',
    'queries': ['agent sandbox'],
    'enabled': True,
    'note': '一线吐槽',
}


def research_row(**changes):
    defaults = {
        'title': '[RFC] Stateful agent prefix cache affinity vs multi-tenant fairness trade-off',
        'body': (
            'Multi-turn agent sessions suffer severe prefix cache eviction and tail latency contention '
            'under concurrent multi-tenant traffic; sticky session routing creates load imbalance and starvation.'
        ),
    }
    defaults.update(changes)
    return row(**defaults)


class BriefTest(RadarFixture):
    def setUp(self):
        super().setUp()
        (self.root / 'demand-sources.json').write_text(json.dumps({'sources': [SOURCE, RUMOR_SOURCE]}), encoding='utf-8')
        self.radar.demands = DemandCollector(self.radar)
        self.collector = self.radar.demands
        self.brief = self.collector.brief
        for target in ('radar.demands.utcnow', 'radar.demand_brief.utcnow'):
            clock = patch(target, return_value=NOW)
            clock.start()
            self.addCleanup(clock.stop)
        sleep = patch('radar.personalization.time.sleep')
        sleep.start()
        self.addCleanup(sleep.stop)
        config = self.radar.personalizer.load()
        config['settings'].update(
            enabled=True,
            automatic=False,
            base_url='https://model.example/v1',
            model='fixture',
            daily_tokens=1000000,
        )
        self.radar.personalizer.save(**config, api_key='fake-key')

    def store(self, samples=None, rumor_samples=None):
        def fake_rows(source, since):
            if source['id'] == 'hn-pain-comments':
                items = rumor_samples or []
                return items, len(items), True, 'ok'
            items = samples if samples is not None else [research_row()]
            return items, len(items), True, 'ok'

        with patch.object(self.collector, 'source_rows', side_effect=fake_rows):
            self.collector.collect()

    def reply(self, *args, **kwargs):
        body = kwargs['json']
        prompt = body['messages'][0]['content']
        docs = json.loads(body['messages'][1]['content'])['items']
        if prompt.startswith(PROMPTS['screen']):
            values = {'score': 90, 'confidence': 'medium', 'kind': 'research', 'theme': 'inference-support'}
        elif prompt.startswith(PROMPTS['translate']):
            values = {
                'title': '多轮会话亲和路由与多租户公平性冲突',
                'summary': '粘性路由保护前缀缓存但引发负载倾斜，轮询路由则导致多轮缓存频繁逐出与首字延迟恶化。',
                'conditions': '跨源架构提案与一线并发负载讨论；硬件与实测分布待核验。',
            }
        elif prompt.startswith(PROMPTS['assess']):
            values = {
                'score': 88,
                'confidence': 'medium',
                'decision': 'read',
                'reason': '揭示有状态会话缓存局部性与多租户负载均衡之间的基础权衡。',
                'next_step': '先查现有缓存感知网关论文，再用CPU模拟多轮长短会话混合到达测量尾延迟。',
                'evidence': '公开提案与网友讨论指明冲突机制，尚缺统一基准复现。',
            }
        else:
            values = {
                'direction_title': '多轮 Agent 会话的前缀缓存亲和路由与多租户公平准入协同机制',
                'core_tension': '严格会话粘性导致热点节点过载与饥饿，无状态负载均衡又破坏跨轮次前缀局部性，单一工程补丁无法兼顾尾延迟与公平性。',
                'grassroots_pulse': '一线网友普遍吐槽生产环境中长上下文 Agent 一旦跨实例漂移就会引发延迟雪崩，现有网关缺少缓存容量感知。',
                'paper_cut': '建模缓存驻留收益与排队延迟代价的联合效用函数；在 CPU 上用 Trace 驱动仿真对比粘性路由、JSQ 与效用调度。',
                'preview_title': '有缓存的请求该先排吗？',
                'preview_problem': '去有缓存的副本更快，但一直让这类请求先走，别人会等太久。',
                'preview_takeaway': '先用 CPU 模拟排队，看看没有缓存的租户多等多久。',
            }
        return Mock(
            status_code=200,
            json=Mock(
                return_value={
                    'usage': {'prompt_tokens': 100, 'completion_tokens': 50, 'total_tokens': 150},
                    'choices': [{'message': {'content': json.dumps({'items': [{'id': d['id'], **values} for d in docs]})}}],
                }
            ),
        )

    def test_incremental_cache_uses_shared_budget_and_preserves_other_automation(self):
        self.store()
        with patch('radar.personalization.requests.post', side_effect=self.reply) as request:
            first = self.brief.run()
            second = self.brief.run()
        self.assertEqual(request.call_count, 4)
        self.assertEqual((first['status'], second['processed']), ('ok', 0))
        self.assertEqual(second['stages']['translate']['reused'], 1)
        self.assertEqual(second['stages']['synthesize']['reused'], 1)
        self.assertEqual(self.radar.personalizer.status()['charged'], 600)
        self.assertFalse(self.radar.personalizer.load()['settings']['automatic'])
        cards = self.brief.view()['cards']
        self.assertEqual(len(cards), 1)
        self.assertIn('前缀缓存亲和路由', cards[0]['synthesis']['direction_title'])

    def test_profile_change_reuses_translation_but_recomputes_relevance_and_synthesis(self):
        self.store()
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        config = self.radar.personalizer.load()
        config['profile']['goal'] = '研究多租户 Agent 网关公平性与隔离机制'
        self.radar.personalizer.save(**config)
        self.assertTrue(self.brief.view()['stale'])
        with patch('radar.personalization.requests.post', side_effect=self.reply) as request:
            result = self.brief.run()
        self.assertEqual(request.call_count, 3)
        self.assertEqual(result['stages']['translate']['reused'], 1)

    def test_read_tracks_semantic_change_not_activity_timestamp(self):
        self.store()
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        self.brief.feedback('inference-support', 'follow')
        self.brief.feedback('inference-support', 'read')
        self.assertEqual(self.brief.view()['cards'], [])
        self.assertEqual(len(self.brief.view(include_seen=True)['cards']), 1)
        self.store([research_row(updated=NOW.isoformat(), comment_count=30)])
        with patch('radar.personalization.requests.post', side_effect=AssertionError('Unchanged text must reuse cache')):
            self.brief.run()
        self.assertEqual(self.brief.view()['cards'], [])
        self.store([research_row(state_reason='not_planned')])
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        self.assertTrue(self.brief.view(following=True)['cards'][0]['updated'])

    def test_ignore_and_restore_are_reversible(self):
        self.store()
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        self.brief.feedback('inference-support', 'ignore')
        self.assertEqual(self.brief.view()['cards'], [])
        self.brief.feedback('inference-support', 'restore')
        self.assertEqual(len(self.brief.view()['cards']), 1)
        with self.assertRaises(ValueError):
            self.brief.feedback('invalid', 'read')

    def test_budget_stop_keeps_published_brief_and_resumable_cache(self):
        self.store()
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        before = self.brief.path.read_bytes()
        self.store([research_row(title='[RFC] New cache pressure vs admission fairness trade-off')])
        config = self.radar.personalizer.load()
        config['settings']['daily_tokens'] = 1000
        self.radar.personalizer.save(**config)
        with patch('radar.personalization.requests.post') as request:
            result = self.brief.run()
        self.assertEqual(result['status'], 'budget')
        self.assertEqual(self.brief.path.read_bytes(), before)
        request.assert_not_called()

    def test_invalid_output_retries_five_times_then_reports_error(self):
        self.store()
        response = Mock(status_code=200, json=Mock(return_value={'choices': [{'message': {'content': '{}'}}]}))
        with patch('radar.personalization.requests.post', return_value=response) as request:
            result = self.brief.run()
        self.assertEqual(request.call_count, 6)
        self.assertEqual(result['status'], 'error')
        self.assertFalse(self.brief.path.exists())
        self.assertEqual(self.brief.view()['last_run']['status'], 'error')

    def test_chinese_validation_rejects_english_and_unknown_theme(self):
        def payload(item):
            return {'choices': [{'message': {'content': json.dumps({'items': [{'id': 0, **item}]})}}]}

        with self.assertRaises(ValueError):
            self.brief.validate('translate', payload({'title': 'English', 'summary': '摘要', 'conditions': '待核验'}), 1)
        with self.assertRaises(ValueError):
            self.brief.validate('screen', payload({'score': 90, 'confidence': 'high', 'kind': 'research', 'theme': 'made-up'}), 1)
        with self.assertRaises(ValueError):
            self.brief.validate(
                'synthesize',
                payload({'direction_title': 'English only', 'core_tension': '矛盾', 'grassroots_pulse': '风向', 'paper_cut': '切口'}),
                1,
            )

    def test_default_page_shows_synthesized_research_direction_with_originals_and_csrf(self):
        rumor = research_row(
            url='https://news.ycombinator.com/item?id=9991',
            title='In production sticky KV routing melts down multi-tenant agent clusters',
            body='In production we tried sticky routing for multi-turn agents and hit severe hot-shard starvation and tail latency spikes.',
            state='feedback',
        )
        self.store(samples=[research_row()], rumor_samples=[rumor])
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        client = create_app(self.radar).test_client()
        with patch('radar.personalization.requests.post', side_effect=AssertionError('GET must not call models')):
            page = client.get('/demands')
            hub = client.get('/brief')
            raw = client.get('/demands?view=all')
        soup = BeautifulSoup(page.data, 'html.parser')
        card = soup.select_one('.brief-card')
        self.assertEqual(card.select_one('h2').get_text(strip=True), '有缓存的请求该先排吗？')
        self.assertIn('别人会等太久', card.select_one('.brief-preview').text)
        self.assertIn('没有缓存的租户多等多久', card.select_one('.brief-preview').text)
        details = card.select_one('details.brief-details')
        self.assertFalse(details.has_attr('open'))
        self.assertIn('前缀缓存亲和路由与多租户公平准入协同机制', details.text)
        self.assertIn('网友谈论与小道消息', details.text)
        self.assertIsNotNone(details.select_one(f'a[href="{research_row()["url"]}"]'))
        self.assertIn('有缓存的请求该先排吗？', hub.get_data(as_text=True))
        self.assertIsNone(soup.select_one('.demand-summary'))
        self.assertIn(research_row()['title'].encode(), raw.data)
        self.assertEqual(client.post('/demands/feedback', data={'theme': 'inference-support', 'action': 'read'}).status_code, 403)
        csrf = soup.select_one('input[name=csrf]')['value']
        self.assertEqual(
            client.post('/demands/feedback', data={'csrf': csrf, 'theme': 'inference-support', 'action': 'read'}).status_code,
            303,
        )

    def test_daily_demand_collection_uses_own_switch_not_global_reevaluation(self):
        self.collector.config['brief_automatic'] = True
        with (
            patch.object(self.collector, 'source_rows', return_value=([research_row()], 1, True, 'ok')),
            patch('radar.personalization.requests.post', side_effect=self.reply),
            patch.object(self.radar.personalizer, 'run', side_effect=AssertionError('No paper/news reevaluation')),
        ):
            result = self.collector.collect()
        self.assertEqual(result['brief']['status'], 'ok')
        self.assertFalse(self.radar.personalizer.load()['settings']['automatic'])

    def test_single_repo_bugs_excluded_while_tension_cases_and_not_planned_rfcs_qualify(self):
        # Single-repo bugs & chores are blocked before spending LLM tokens
        for bad in (
            {'title': 'fix(gateway): connection silently fail on idle watch', 'narrow_bug': True},
            {'state': 'closed'},
            {'title': '[CI] Cache worker crash'},
            {'state': 'case', 'title': 'Customer showcase', 'excerpt': 'Everything worked smoothly in our launch.'},
        ):
            sample = research_row(**bad)
            sample.update(level='core', topics=['推理服务与性能支撑'], signal_tier='rfc')
            self.assertTrue(candidate_reason(sample), msg=f'Expected exclusion for {bad}')

        # Production war stories WITH explicit system trade-offs DO qualify as research motivation!
        good_case = research_row(
            state='case',
            title='Multi-tenant sandbox cold start vs memory overcommit trade-off',
            excerpt='Prewarming microVMs creates severe memory fragmentation and noisy neighbor contention.',
        )
        good_case.update(level='core', topics=['Agent 执行环境与资源管理'], signal_tier='practice', narrow_bug=False)
        self.assertEqual(candidate_reason(good_case), '')

        # Closed as not_planned architectural RFC still qualifies
        unmet_rfc = research_row(state='closed', state_reason='not_planned')
        unmet_rfc.update(level='core', topics=['推理服务与性能支撑'], signal_tier='rfc', narrow_bug=False)
        self.assertEqual(candidate_reason(unmet_rfc), '')

    def test_diversity_selector_prevents_single_repo_monopoly_and_elevates_rumors(self):
        repo_items = [
            (
                {
                    'url': f'https://github.com/agentgateway/agentgateway/issues/{100 + i}',
                    'source_id': 'agentgateway',
                    'signal_tier': 'rfc',
                },
                {'theme': 'gateway-governance', 'score': 95 - i, 'kind': 'research', 'confidence': 'high'},
            )
            for i in range(4)
        ]
        rumor_item = (
            {
                'url': 'https://news.ycombinator.com/item?id=8888',
                'source_id': 'hn-pain-comments',
                'signal_tier': 'rumor',
            },
            {'theme': 'gateway-governance', 'score': 84, 'kind': 'research', 'confidence': 'medium'},
        )
        discuss_item = (
            {
                'url': 'https://lobste.rs/s/xyz999',
                'source_id': 'lobsters-systems',
                'signal_tier': 'rumor',
            },
            {'theme': 'gateway-governance', 'score': 86, 'kind': 'research', 'confidence': 'high'},
        )
        chosen = _select_diverse_deep_candidates([*repo_items, rumor_item, discuss_item], set())
        urls = [r['url'] for r, _ in chosen]
        # Must include both grassroots items and at most 1 item from agentgateway/agentgateway
        self.assertIn('https://news.ycombinator.com/item?id=8888', urls)
        self.assertIn('https://lobste.rs/s/xyz999', urls)
        self.assertEqual(sum('agentgateway/agentgateway' in u for u in urls), 1)

    def test_followed_issue_closure_is_an_update_even_if_no_longer_recommended(self):
        self.store()
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        self.brief.feedback('inference-support', 'follow')
        self.brief.feedback('inference-support', 'read')
        self.store([research_row(state='closed', state_reason='completed')])
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        cards = self.brief.view(following=True)['cards']
        self.assertEqual(len(cards), 1)
        self.assertTrue(cards[0]['updated'])
        self.assertEqual(cards[0]['lead']['state'], 'closed')

    def test_comment_counts_do_not_rotate_equally_scored_deep_candidates(self):
        samples = [research_row(url=f'https://github.com/org{i}/repo{i}/issues/1') for i in range(5)]
        self.store(samples)
        with patch('radar.personalization.requests.post', side_effect=self.reply):
            self.brief.run()
        before = {m['url'] for m in self.brief.view()['cards'][0]['members']}
        self.store([{**s, 'comment_count': i * 19} for i, s in enumerate(reversed(samples))])
        with patch('radar.personalization.requests.post', side_effect=AssertionError('Counts must not force reassessment')):
            self.brief.run()
        self.assertEqual(before, {m['url'] for m in self.brief.view()['cards'][0]['members']})

    def test_brief_failure_does_not_discard_collection_health_or_raw_materials(self):
        self.collector.config['brief_automatic'] = True
        with (
            patch.object(self.collector, 'source_rows', return_value=([research_row()], 1, True, 'ok')),
            patch.object(self.brief, 'run', side_effect=ValueError('simulated failure')),
        ):
            result = self.collector.collect()
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['ok'], 2)
        self.assertEqual(result['brief']['status'], 'error')
        self.assertEqual(len(self.collector.view()['items']), 1)
        self.assertTrue((self.radar.data_dir / 'demand-last-run.json').exists())

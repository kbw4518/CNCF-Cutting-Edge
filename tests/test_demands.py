from datetime import timedelta
import json
import os
from pathlib import Path
from unittest.mock import patch

from radar.core import collection_lock
from radar.demands import DemandCollector, classify
from radar.web import create_app
from test_radar import RadarFixture, NOW

SOURCE = {'id': 'vllm', 'name': 'vLLM', 'kind': 'github', 'scope': 'core',
          'ecosystem': '国际上游', 'repo': 'vllm-project/vllm',
          'url': 'https://github.com/vllm-project/vllm/issues', 'enabled': True, 'note': '核验渠道'}


def row(**changes):
    return {'title': 'Prefix cache eviction causes high TTFT for multi-turn agents',
            'url': 'https://github.com/vllm-project/vllm/issues/1',
            'body': 'Our multi-turn agent requests suffer from cache eviction under concurrent traffic. We need fair admission control.',
            'created': NOW.isoformat(), 'updated': NOW.isoformat(), 'state': 'open', 'state_reason': '',
            'labels': [], 'comments': [], 'comment_count': 0, 'comments_complete': True, **changes}


class DemandTest(RadarFixture):
    def setUp(self):
        super().setUp()
        (self.root / 'demand-sources.json').write_text(json.dumps({'sources': [SOURCE]}), encoding='utf-8')
        self.collector = DemandCollector(self.radar)
        self.radar.demands = self.collector
        clock = patch('radar.demands.utcnow', return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def test_collect_is_idempotent_and_keeps_raw_comments_without_model_calls(self):
        data = row(comments=[{'body': 'Please reproduce on latest version', 'url': row()['url'] + '#comment', 'created': NOW.isoformat()}])
        with patch.object(self.collector, 'source_rows', return_value=([data], 1, False, 'limited')):
            with patch.object(self.radar.personalizer, 'run', side_effect=AssertionError('No model calls')):
                first = self.collector.collect()
                second = self.collector.collect()
        self.assertEqual((first['new'], second['new'], second['modified']), (1, 0, 0))
        stored = self.collector.view()['items'][0]
        self.assertEqual(stored['comments'], data['comments'])
        raw = self.radar.materials_root / 'frontier/demand-vllm/2026/11/raw.json'
        self.assertEqual(json.loads(raw.read_text(encoding='utf-8'))['items'][0]['body'], data['body'])
        self.assertFalse(self.collector.view()['channels'][0]['health']['scan_complete'])

    def test_failed_refresh_preserves_previous_evidence_and_records_failure(self):
        with patch.object(self.collector, 'source_rows', return_value=([row()], 1, True, 'ok')):
            self.collector.collect()
        with patch.object(self.collector, 'source_rows', side_effect=ValueError('HTTP 429')):
            result = self.collector.collect()
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(len(self.collector.view()['items']), 1)
        health = self.collector.view()['channels'][0]['health']
        self.assertEqual(health['status'], 'error')
        self.assertTrue(health['last_success'])

    def test_date_filter_missing_body_and_closed_unmet_request_are_explicit(self):
        samples = [row(), row(url=row()['url']+'2', updated=(NOW-timedelta(days=61)).isoformat()),
                   row(url=row()['url']+'3', body=''), row(url=row()['url']+'4', state='closed', state_reason='not_planned')]
        with patch.object(self.collector, 'source_rows', return_value=(samples, 4, True, 'ok')):
            result = self.collector.collect()
        self.assertEqual(len(self.collector.view()['items']), 2)
        self.assertEqual(result['sources'][0]['excluded'], {'不在近 60 天活动窗口': 1, '缺少问题正文': 1})
        self.assertTrue(any(r['state_reason'] == 'not_planned' for r in self.collector.view()['items']))

    def test_graphql_reads_issues_and_reports_partial_comments(self):
        node = {'title': row()['title'], 'url': row()['url'], 'body': row()['body'], 'createdAt': NOW.isoformat(),
                'updatedAt': NOW.isoformat(), 'state': 'OPEN', 'stateReason': None, 'labels': {'nodes': []},
                'comments': {'totalCount': 12, 'nodes': []}}
        response = {'data': {'repository': {'issues': {'nodes': [node], 'totalCount': 1,
                     'pageInfo': {'hasNextPage': False, 'endCursor': 'end'}}}}}
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'fixture'}), patch.object(self.collector, 'fetch', return_value=json.dumps(response)) as fetch:
            rows, count, complete, note = self.collector.github(SOURCE, NOW-timedelta(days=60))
        self.assertEqual(count, 1)
        self.assertTrue(complete)
        self.assertFalse(rows[0]['comments_complete'])
        self.assertIn('issues(first:50', fetch.call_args.args[2]['query'])
        self.assertNotIn('pullRequests', fetch.call_args.args[2]['query'])

    def test_anonymous_rest_excludes_pr(self):
        issue = {'title': row()['title'], 'html_url': row()['url'], 'body': row()['body'], 'created_at': NOW.isoformat(),
                 'updated_at': NOW.isoformat(), 'state': 'open', 'labels': [], 'comments': 2}
        with patch.dict(os.environ, {}, clear=True), patch.object(self.collector, 'fetch', return_value=json.dumps([issue, {**issue, 'pull_request': {}}])):
            rows, count, complete, note = self.collector.github(SOURCE, NOW-timedelta(days=60))
        self.assertEqual((len(rows), count), (1, 2))
        self.assertFalse(rows[0]['comments_complete'])

    def test_blocked_or_cross_host_redirect_never_receives_github_token(self):
        with patch.dict(os.environ, {'GITHUB_TOKEN': 'fixture'}), patch('radar.demands.requests.Session.request') as request:
            with self.assertRaisesRegex(ValueError, '范围'):
                self.collector.fetch('https://attacker.example/steal', SOURCE)
        request.assert_not_called()

    def test_page_is_local_paginated_escapes_evidence_and_validates_filters(self):
        with patch.object(self.collector, 'source_rows', return_value=([row(body='<script>alert(1)</script> Cache latency issue with concurrent inference requests.')], 1, True, 'ok')):
            self.collector.collect()
        app = create_app(self.radar)
        client = app.test_client()
        with patch.object(self.collector, 'fetch', side_effect=AssertionError('GET must not fetch')):
            page = client.get('/demands')
            raw = client.get('/demands?view=all')
            directory = client.get('/sources?group=demands')
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b'<script>alert(1)</script>', raw.data)
        self.assertIn(b'/sources?group=demands', page.data)
        self.assertNotIn(b'https://github.com/vllm-project/vllm/issues', page.data)
        self.assertIn(b'https://github.com/vllm-project/vllm/issues', directory.data)
        self.assertIn('扫描 1 · 候选 1 · 收录 1'.encode(), directory.data)
        self.assertEqual(client.get('/demands?level=invalid').status_code, 400)
        self.assertEqual(client.post('/demands/collect').status_code, 403)

    def test_collect_lock_prevents_duplicate_run(self):
        with collection_lock(self.radar.data_dir/'demands.lock') as acquired:
            self.assertTrue(acquired)
            self.assertEqual(self.collector.collect()['status'], 'busy')

    def test_recovery_channel_filters_unrelated_issues_and_paused_sources_stay_archived(self):
        channel = {**SOURCE, 'focus_topic': 'Agent 长任务与故障恢复'}
        self.collector.sources = [channel]
        unrelated = row()
        recovery = row(url=row()['url']+'2', title='Workflow checkpoint is lost after restart',
                       body='The workflow cannot resume from its checkpoint after a worker restart.')
        with patch.object(self.collector, 'source_rows', return_value=([unrelated, recovery], 2, True, 'ok')):
            self.collector.collect()
        self.assertEqual([item['url'] for item in self.collector.view()['items']], [recovery['url']])
        self.collector.sources = [{**channel, 'enabled': False}]
        self.assertEqual(self.collector.view()['items'], [])
        raw = self.radar.materials_root / 'frontier/demand-vllm/2026/11/raw.json'
        self.assertEqual(len(json.loads(raw.read_text(encoding='utf-8'))['items']), 2)

    def test_practice_is_not_reported_as_open_bug_and_generic_marketing_is_excluded(self):
        source = {**SOURCE, 'kind': 'rss', 'scope': 'adjacent'}
        item, _ = classify(row(state='case', body=row()['body'] + ' This causes resource contention.'), source)
        self.assertEqual(item['demand_kind'], '实践复盘')
        self.assertEqual(item['state'], 'case')
        self.assertIsNone(classify(row(title='Product announcement',body='Our brand new AI product is now available worldwide.'), source)[0])

    def test_empty_discourse_search_is_valid_but_error_page_is_not_empty(self):
        source = {**SOURCE, 'kind': 'discourse', 'url': 'https://discuss.example.org', 'queries': ['GPU']}
        empty = {'posts': [], 'grouped_search_result': {}}
        with patch.object(self.collector, 'fetch', return_value=json.dumps(empty)):
            rows, scanned, complete, note = self.collector.discourse(source, NOW-timedelta(days=60))
        self.assertEqual((rows, scanned), ([], 0))
        with patch.object(self.collector, 'fetch', return_value=json.dumps({'errors': ['blocked']})):
            with self.assertRaises(ValueError):
                self.collector.discourse(source, NOW-timedelta(days=60))

    def test_meituan_rss_uses_documented_url_date_and_missing_date_is_counted(self):
        source = {**SOURCE, 'id': 'meituan-cases', 'kind': 'rss', 'endpoint': 'https://tech.meituan.com/feed/'}
        xml = '<rss><channel><item><title>Inference bottleneck</title><link>https://tech.meituan.com/2026/11/01/example.html</link><description>GPU inference faces resource contention and latency problems.</description></item><item><title>No date</title><link>https://tech.meituan.com/example.html</link></item></channel></rss>'
        with patch.object(self.collector, 'fetch', return_value=xml):
            rows, scanned, complete, note = self.collector.source_rows(source, NOW-timedelta(days=60))
        self.assertEqual(rows[0]['created'], '2026-11-01T00:00:00+08:00')
        self.assertIn('URL', rows[0]['date_source'])
        self.assertEqual(rows[1]['created'], '')

    def test_observed_item_excluded_on_refresh_leaves_index_but_raw_is_retained(self):
        with patch.object(self.collector, 'source_rows', return_value=([row()], 1, True, 'ok')):
            self.collector.collect()
        with patch.object(self.collector, 'source_rows', return_value=([row(title='Weekly meeting announcement')], 1, True, 'ok')):
            self.collector.collect()
        self.assertEqual(self.collector.view()['items'], [])
        raw=self.radar.materials_root/'frontier/demand-vllm/2026/11/raw.json'
        self.assertIn('Weekly meeting announcement',raw.read_text(encoding='utf-8'))


    def test_https_token_cannot_follow_downgrade_or_port_change(self):
        for target in ('http://api.github.com/graphql', 'https://api.github.com:8443/graphql'):
            with patch.dict(os.environ, {'GITHUB_TOKEN': 'fixture'}), patch('radar.demands.requests.Session.request') as request:
                response = request.return_value.__enter__.return_value
                response.is_redirect = True
                response.headers = {'Location': target}
                with self.assertRaisesRegex(ValueError, '范围'):
                    self.collector.fetch('https://api.github.com/graphql', SOURCE)
                self.assertEqual(request.call_count, 1)

    def test_incomplete_refresh_retains_body_and_comments_with_disclosure(self):
        comment = {'body': 'Confirmed on our deployment', 'url': row()['url']+'#reply', 'created': NOW.isoformat()}
        with patch.object(self.collector, 'source_rows', return_value=([row(comments=[comment], comment_count=1)], 1, True, 'ok')):
            self.collector.collect()
        with patch.object(self.collector, 'source_rows', return_value=([row(body='')], 1, True, 'ok')):
            result = self.collector.collect()
        saved = self.collector.view()['items'][0]
        self.assertEqual(saved['comments'], [comment])
        self.assertIn('refresh_warning', saved)
        self.assertEqual(result['sources'][0]['retained_incomplete'], 1)
        with patch.object(self.collector, 'source_rows', return_value=([row(comment_count=2, comments_complete=False)], 1, True, 'ok')):
            self.collector.collect()
        saved = self.collector.view()['items'][0]
        self.assertEqual(saved['comments'], [comment])
        self.assertTrue(saved['comments_retained_from_previous'])
        self.assertNotIn('refresh_warning', saved)

    def test_hn_hiring_excluded_but_launch_user_problem_is_preserved(self):
        source = {**SOURCE, 'kind': 'hn', 'scope': 'broad'}
        for title in ('Ask HN: Who wants to be hired? (November 2026)', 'Ask HN: Who is hiring?'):
            self.assertIsNone(classify(row(title=title), source)[0])
        self.assertIsNotNone(classify(row(title='Launch HN: Inference service'), source)[0])

    def test_latest_sort_compares_absolute_time_and_topics_use_current_scope(self):
        rows = [row(title='Earlier', updated='2026-11-02T08:00:00+08:00'),
                row(title='Later', url=row()['url']+'2', updated='2026-11-02T07:00:00Z')]
        with patch.object(self.collector, 'source_rows', return_value=(rows, 2, True, 'ok')):
            self.collector.collect()
        client = create_app(self.radar).test_client()
        with patch('radar.demand_web.render_template', return_value='ok') as render:
            client.get('/demands?view=all&order=updated')
        data = render.call_args.kwargs
        self.assertEqual([r['title'] for r in data['rows']], ['Later', 'Earlier'])
        self.assertEqual(data['topic_counts']['Agent 网关与多租户治理'], 2)
        with patch('radar.demand_web.render_template', return_value='ok') as render:
            client.get('/demands?view=all&level=adjacent')
        self.assertEqual(dict(render.call_args.kwargs['topic_counts']), {})

    def test_proposal_only_filters_single_repo_bugs_and_small_prs_but_keeps_rfcs(self):
        proposal_source = {**SOURCE, 'proposal_only': True, 'signal_tier': 'rfc'}
        bug_row = row(
            title='fix(proxy): watch connection silently disconnect after idle timeout',
            labels=['kind/bug'],
            body='The TCP watch silently fails without reconnecting in agentgateway.',
        )
        small_pr_row = row(
            title='feat(execd): add caller-bound idempotency header',
            body='Need an Idempotency-Key header on POST /command.',
            comments=[{'body': 'The first slice is ready for review: #3329.', 'url': row()['url'], 'created': NOW.isoformat()}],
        )
        rfc_row = row(
            title='[RFC] Multi-tenant sandbox warm pool admission vs memory fragmentation trade-off',
            body='Prewarming sandboxes reduces cold start tail latency but causes severe memory contention and starvation across tenants.',
        )
        self.assertIsNone(classify(bug_row, proposal_source)[0])
        self.assertIsNone(classify(small_pr_row, proposal_source)[0])
        kept, _ = classify(rfc_row, proposal_source)
        self.assertIsNotNone(kept)
        self.assertEqual(kept['signal_tier'], 'rfc')

    def test_grassroots_collectors_extract_thread_replies_and_atom_feeds(self):
        # 1. Lobsters thread where OP is a link post and insight lives in comments
        lob_source = {
            'id': 'lobsters-systems', 'name': 'Lobsters', 'kind': 'lobsters',
            'signal_tier': 'rumor', 'scope': 'core', 'ecosystem': '社区风向',
            'url': 'https://lobste.rs/', 'endpoint': 'https://lobste.rs',
            'tags': ['ai'], 'enabled': True,
        }
        tag_payload = [{
            'short_id': 'abc123', 'title': 'Running untrusted MCP agent sandboxes at scale',
            'created_at': NOW.isoformat(), 'comment_count': 2, 'score': 25, 'tags': ['ai', 'virtualization'],
        }]
        detail_payload = {
            'short_id': 'abc123', 'short_id_url': 'https://lobste.rs/s/abc123',
            'title': 'Running untrusted MCP agent sandboxes at scale',
            'url': 'https://example.org/post', 'description_plain': '',
            'submitter_user': 'syseng', 'comment_count': 2, 'tags': ['ai', 'virtualization'],
            'comments': [{
                'short_id': 'c1', 'created_at': NOW.isoformat(), 'commenting_user': {'username': 'kerneldev'},
                'url': 'https://lobste.rs/s/abc123#c_c1',
                'comment_plain': 'In production we tried Firecracker warm pools for MCP agents, and the dirty secret is memory snapshot thrashing and cold start tail latency trade-offs.',
            }],
        }
        with patch.object(self.collector, 'fetch', side_effect=[json.dumps(tag_payload), json.dumps(detail_payload)]):
            rows, scanned, complete, _ = self.collector.source_rows(lob_source, NOW - timedelta(days=60))
        self.assertEqual(len(rows), 1)
        classified, _ = classify(rows[0], lob_source)
        self.assertIsNotNone(classified)
        self.assertEqual(classified['signal_tier'], 'rumor')
        self.assertIn('Firecracker warm pools', classified['excerpt'])

        # 2. Atom feed parsing (e.g., Simon Willison / engineering notes)
        atom_source = {
            'id': 'simon-notes', 'name': 'Simon Notes', 'kind': 'rss',
            'signal_tier': 'rumor', 'scope': 'core', 'ecosystem': '社区风向',
            'url': 'https://simonwillison.net/', 'endpoint': 'https://simonwillison.net/atom/everything/',
            'enabled': True,
        }
        atom_xml = (
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
            '<title>MCP authorization and multi-tenant sandbox isolation bottleneck</title>'
            '<link rel="alternate" href="https://simonwillison.net/2026/Nov/02/mcp/"/>'
            f'<updated>{NOW.isoformat()}</updated>'
            '<content>Practitioners hit fundamental delegation flaws and security isolation trade-offs in remote MCP gateways.</content>'
            '</entry></feed>'
        )
        with patch.object(self.collector, 'fetch', return_value=atom_xml):
            arows, _, _, _ = self.collector.source_rows(atom_source, NOW - timedelta(days=60))
        self.assertEqual(len(arows), 1)
        item, _ = classify(arows[0], atom_source)
        self.assertIsNotNone(item)
        self.assertEqual(item['signal_tier'], 'rumor')

        # 3. Signal tier filter validation on /demands?view=all&tier=rumor
        client = create_app(self.radar).test_client()
        self.assertEqual(client.get('/demands?view=all&tier=rumor').status_code, 200)
        self.assertEqual(client.get('/demands?view=all&tier=invalid_tier').status_code, 400)

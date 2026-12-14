from copy import deepcopy
from datetime import timedelta
import json
import subprocess
import sys
from unittest.mock import Mock, call, patch

from bs4 import BeautifulSoup
import requests

from radar.core import collection_lock
from radar.personalization import DIRECTIONS, deprioritized, profile_boost
from radar.ranking import research_ranking
from radar.web import create_app
from test_radar import RadarFixture, NOW, source


class PersonalizationTest(RadarFixture):
    def setUp(self):
        super().setUp()
        self.ai = self.radar.personalizer
        self.ai_clock = patch("radar.personalization.utcnow", return_value=NOW)
        self.ai_now = self.ai_clock.start()
        self.addCleanup(self.ai_clock.stop)
        retry_sleep = patch("radar.personalization.time.sleep")
        self.retry_sleep = retry_sleep.start()
        self.addCleanup(retry_sleep.stop)

    def enable(self, **settings):
        config = self.ai.load()
        config["settings"].update(enabled=True, base_url="https://model.example/v1", model="small-model")
        config["settings"].update(settings)
        self.ai.save(**config, api_key="fake-test-key")
        return config

    def reply(self, decision="read", confidence="medium", usage=True, **overrides):
        def respond(*args, **kwargs):
            articles = json.loads(kwargs["json"]["messages"][1]["content"])["articles"]
            results = [{"id": e["id"], "score": 85, "decision": decision, "confidence": confidence,
                        "title": "GPU 调度机制与研究线索", "summary": "摘录介绍 GPU 调度方案。",
                        "reason": "与研究画像中的资源调度相关。", "next_step": "核验调度假设与实验基线。", **overrides} for e in articles]
            payload = {"choices": [{"message": {"content": json.dumps({"items": results})}}]}
            if usage:
                payload["usage"] = {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}
            return Mock(status_code=200, json=Mock(return_value=payload))
        return respond

    def test_direction_options_save_scope_and_do_not_call_model(self):
        config = self.enable()
        credential = self.ai.stored()['credential']
        client = create_app(self.radar).test_client()
        with patch('radar.personalization.requests.post') as post:
            page = BeautifulSoup(client.get('/personalization').data, 'html.parser')
            options = page.select('input[name=topics]')
            self.assertEqual([option['value'] for option in options], list(DIRECTIONS))
            self.assertTrue(all(option.has_attr('checked') for option in options))
            selected = list(DIRECTIONS)[1]
            data = {**config['profile'], **config['settings'], 'csrf': page.select_one('input[name=csrf]')['value'],
                    'topics': [selected], 'enabled': '1', 'automatic': '1', 'json_mode': '1'}
            self.assertEqual(client.post('/personalization', data=data).status_code, 303)
            saved = self.ai.load()
            self.assertEqual(saved['profile']['topics'], [selected])
            self.assertEqual(self.ai.context(saved)['topics'], {selected: DIRECTIONS[selected]['scope']})
            self.assertNotIn('institution', self.ai.context(saved))
            self.assertEqual(self.ai.stored()['credential'], credential)
            data['topics'] = ['GPU 与调度']
            self.assertEqual(client.post('/personalization', data=data).status_code, 400)
            self.assertEqual(self.ai.load()['profile']['topics'], [selected])
            post.assert_not_called()

    def test_direction_boost_uses_content_instead_of_feed_categories(self):
        profile = {**self.ai.load()['profile'], 'keywords': '', 'avoid': ''}
        item = {'title': 'Agent sandbox warm pool', 'summary': '', 'topics': []}
        self.assertEqual(profile_boost(item, profile), 4)
        item.update(title='GPU scheduling', topics=['GPU 与调度'])
        self.assertEqual(profile_boost(item, profile), 0)
        profile['topics'] = [list(DIRECTIONS)[2]]
        item['title'] = 'MCP tool authorization'
        self.assertEqual(profile_boost(item, profile), 4)
        profile['topics'] = []
        self.assertEqual(profile_boost(item, profile), 0)

    def test_disabled_and_browsing_never_call_model(self):
        self.add("one")
        client = create_app(self.radar).test_client()
        with patch("radar.personalization.requests.post") as post:
            self.assertEqual(self.ai.run()["status"], "disabled")
            self.enable()
            for url in ("/", "/?view=all", "/personalization", "/digest.md"):
                self.assertEqual(client.get(url).status_code, 200)
            post.assert_not_called()

    def test_million_token_budget_preserves_usage_key_and_cache(self):
        config = self.enable()
        self.add('one')
        with patch('radar.personalization.requests.post', side_effect=self.reply()):
            self.ai.run()
        before = self.ai.status()
        credential = self.ai.stored()['credential']
        cache_key = self.ai.key(self.radar.entries()[0], config)
        config['settings']['daily_tokens'] = 1000000
        self.ai.save(**config)
        after = self.ai.status()
        self.assertEqual(after['daily_tokens'], 1000000)
        for field in ('items', 'charged', 'calls'):
            self.assertEqual(after[field], before[field])
        self.assertEqual(self.ai.stored()['credential'], credential)
        self.assertEqual(self.ai.key(self.radar.entries()[0], self.ai.load()), cache_key)
        page = create_app(self.radar).test_client().get('/personalization')
        control = BeautifulSoup(page.data, 'html.parser').select_one('input[name=daily_tokens]')
        self.assertEqual((control['value'], control['max']), ('1000000', '1000000'))
        config['settings']['daily_tokens'] = 1000001
        with self.assertRaises(ValueError):
            self.ai.save(**config)
        self.assertEqual(self.ai.load()['settings']['daily_tokens'], 1000000)

    def test_batches_usage_cache_and_restart(self):
        self.enable()
        for i in range(12):
            self.add(str(i), title=f"GPU inference architecture {i}")
        with patch("radar.personalization.requests.post", side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(), {"status": "ok", "processed": 12})
            self.assertEqual(post.call_count, 2)
            first = post.call_args_list[0].kwargs
            body = first["json"]
            self.assertEqual(len(json.loads(body["messages"][1]["content"])["articles"]), 10)
            self.assertNotIn("示例高校", json.dumps(body, ensure_ascii=False))
            self.assertFalse(first["allow_redirects"])
            self.assertEqual(first["headers"]["Authorization"], "Bearer fake-test-key")
            self.assertEqual(self.ai.run()["processed"], 0)
            self.assertEqual(post.call_count, 2)
        status = self.ai.status()
        self.assertEqual((status["charged"], status["input_tokens"], status["output_tokens"], status["items"]), (300, 200, 100, 12))
        self.assertIsNotNone(status['last']['seconds'])
        self.assertTrue(all(e["ai"] for e in self.radar.entries()))
        restarted = self.make_radar([source()])
        self.assertTrue(all(e["ai"] for e in restarted.entries()))
        self.assertTrue(restarted.personalizer.status()["key_ready"])
        self.assertEqual(restarted.personalizer.api_key(self.ai.load()["settings"]), "fake-test-key")
        self.assertNotIn("fake-test-key", self.ai.path.read_text(encoding="utf-8"))

    def test_dated_budget_exemption_survives_save_restart_and_expires_at_local_midnight(self):
        config = self.enable(daily_tokens=1000)
        self.add('one')
        original_key = self.ai.key(self.radar.entries()[0], config)
        saved = self.ai.stored()
        credential = saved['credential']
        saved['budget_unlimited_day'] = self.ai.status()['day']
        self.ai.path.write_text(json.dumps(saved), encoding='utf-8')
        self.ai.save(**config)
        self.assertEqual(self.ai.stored()['credential'], credential)
        restarted = self.make_radar([source()]).personalizer
        self.assertTrue(restarted.status()['budget_unlimited'])
        self.assertEqual(restarted.key(self.radar.entries()[0], restarted.load()), original_key)
        with self.ai.db() as db:
            db.execute("INSERT INTO calls(day,started,keys,items,charged,status) VALUES(?,?,'[]',0,1100,'ok')",
                       (self.ai.status()['day'], NOW.isoformat()))
        client = create_app(self.radar).test_client()
        page = BeautifulSoup(client.get('/').data, 'html.parser')
        self.assertFalse(page.select_one('.ranking-update button').has_attr('disabled'))
        self.assertNotIn('今日预算已用完', page.get_text())
        self.assertIn('今日不限额', client.get('/personalization').get_data(as_text=True))
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(automatic=True), {'status': 'ok', 'processed': 1})
            post.assert_called_once()
        self.assertEqual(self.ai.status()['charged'], 1250)
        self.assertEqual(self.ai.load()['settings']['daily_tokens'], 1000)
        self.ai_now.return_value = NOW.replace(hour=16)
        self.assertFalse(self.ai.status()['budget_unlimited'])
        self.add('tomorrow', summary='Long abstract ' * 500)
        with patch('radar.personalization.requests.post') as post:
            self.assertEqual(self.ai.run()['status'], 'budget')
            post.assert_not_called()

    def test_dated_exemption_does_not_continue_after_midnight_during_retry(self):
        self.enable(daily_tokens=1000)
        self.add('one')
        saved = self.ai.stored()
        saved['budget_unlimited_day'] = self.ai.status()['day']
        self.ai.path.write_text(json.dumps(saved), encoding='utf-8')
        def fail_then_midnight(*args, **kwargs):
            self.ai_now.return_value = NOW.replace(hour=16)
            raise requests.Timeout()
        with patch('radar.personalization.requests.post', side_effect=fail_then_midnight) as post:
            self.assertEqual(self.ai.run(), {'status': 'day_changed', 'processed': 0})
            post.assert_called_once()
        self.assertFalse(self.ai.status()['budget_unlimited'])

    def test_cache_ignores_time_school_limits_but_tracks_research_model_content(self):
        config = self.enable()
        self.add("one")
        entry = self.radar.entries()[0]
        original = self.ai.key(entry, config)
        changed = deepcopy(config)
        changed["profile"]["institution"] = "别的学校"
        changed["settings"]["daily_tokens"] = 40000
        changed["settings"]["automatic"] = False
        self.assertEqual(original, self.ai.key({**entry, "date": NOW + timedelta(hours=1)}, changed))
        for field in ("goal", "constraints", "keywords", "avoid", "background"):
            changed = deepcopy(config)
            changed["profile"][field] += "新的目标"
            self.assertNotEqual(original, self.ai.key(entry, changed))
        changed = deepcopy(config)
        changed["settings"]["model"] = "another-model"
        self.assertNotEqual(original, self.ai.key(entry, changed))
        self.assertNotEqual(original, self.ai.key({**entry, "summary": "Changed excerpt"}, config))
        self.assertNotEqual(original, self.ai.key({**entry, "stage": "提案已合并"}, config))

    def test_changed_prompt_reassesses_once_and_preserves_previous_cache(self):
        config = self.enable(daily_tokens=1000000)
        self.add('one')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            with patch('radar.personalization.PROMPT', 'Previous assessment rubric'):
                old_key = self.ai.key(self.radar.entries()[0], config)
                self.assertEqual(self.ai.run(days=30)['processed'], 1)
            new_key = self.ai.key(self.radar.entries()[0], config)
            self.assertNotEqual(old_key, new_key)
            self.assertEqual(self.ai.run(days=30)['processed'], 1)
            self.assertEqual(self.ai.run(days=7)['processed'], 0)
            self.assertEqual(post.call_count, 2)
        with self.ai.db() as db:
            keys = {row[0] for row in db.execute('SELECT key FROM cache')}
        self.assertTrue({old_key, new_key} <= keys)

    def test_encrypted_key_is_retained_replaced_and_deleted(self):
        config = self.enable()
        text = self.ai.path.read_text(encoding="utf-8")
        self.assertNotIn("fake-test-key", text)
        self.assertTrue(json.loads(text)["credential"])
        self.ai.save(**config)
        self.assertEqual(self.ai.api_key(config["settings"]), "fake-test-key")
        self.assertEqual(self.ai.status()["key_source"], "saved")
        self.ai.save(**config, api_key="replacement-test-key")
        self.assertEqual(self.ai.api_key(config["settings"]), "replacement-test-key")
        self.assertNotIn("replacement-test-key", self.ai.path.read_text(encoding="utf-8"))
        self.ai.save(**config, clear_key=True)
        with patch.dict("os.environ", {"RADAR_LLM_API_KEY": ""}):
            self.assertFalse(self.ai.status()["key_ready"])
        self.assertNotIn("credential", self.ai.stored())

    def test_saved_key_survives_new_python_process(self):
        self.enable()
        script = """import sys
from radar.core import Radar
radar = Radar(sys.argv[1], sys.argv[2])
assert radar.personalizer.status()['key_source'] == 'saved'
assert radar.personalizer.api_key(radar.personalizer.load()['settings']) == 'fake-test-key'
print('restart credential check: ok')
"""
        result = subprocess.run([sys.executable, "-c", script, str(self.radar.data_dir), str(self.radar.config_path)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("restart credential check: ok", result.stdout)

    def test_key_is_bound_to_address_and_env_fallback_remains(self):
        config = self.enable()
        different = {**config["settings"], "base_url": "https://another.example/v1"}
        with patch.dict("os.environ", {"RADAR_LLM_API_KEY": ""}):
            self.assertEqual(self.ai.api_key(different), "")
        config["settings"] = different
        self.ai.save(**config)
        self.assertNotIn("credential", self.ai.stored())
        with patch.dict("os.environ", {"RADAR_LLM_API_KEY": "fake-environment-key"}):
            self.assertEqual(self.ai.status()["key_source"], "environment")
            self.ai.save(**config, clear_key=True)
            self.assertTrue(self.ai.status()["key_ready"])

    def test_encryption_failure_keeps_previous_settings_and_key(self):
        config = self.enable()
        before = self.ai.path.read_text(encoding="utf-8")
        config["profile"]["goal"] = "新的研究目标"
        with patch("radar.personalization.protect", side_effect=ValueError("Windows 加密保存失败")):
            with self.assertRaises(ValueError):
                self.ai.save(**config, api_key="another-test-key")
        self.assertEqual(self.ai.path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.ai.api_key(self.ai.load()["settings"]), "fake-test-key")

    def test_corrupt_key_shows_safe_error_and_can_be_replaced(self):
        config = self.enable()
        stored = self.ai.stored()
        stored["credential"] = "not-valid-base64"
        self.ai.path.write_text(json.dumps(stored), encoding="utf-8")
        with patch.dict("os.environ", {"RADAR_LLM_API_KEY": ""}):
            status = self.ai.status()
            self.assertFalse(status["key_ready"])
            self.assertTrue(status["key_error"])
            self.assertNotIn("not-valid-base64", json.dumps(status))
            client = create_app(self.radar).test_client()
            html = client.get('/personalization').get_data(as_text=True)
            self.assertIn("已保存的加密密钥无法读取", html)
            self.ai.save(**config, api_key="repaired-test-key")
            self.assertTrue(self.ai.status()["key_ready"])
            self.assertFalse(self.ai.status()["key_error"])

    def test_changed_profile_does_not_reuse_previous_result(self):
        config = self.enable()
        self.add("one")
        with patch("radar.personalization.requests.post", side_effect=self.reply()) as post:
            self.ai.run()
            config["profile"]["goal"] = "研究训练故障恢复"
            self.ai.save(**config)
            self.assertIsNone(self.radar.entries()[0]["ai"])
            self.assertEqual(research_ranking(self.radar.entries(), NOW), [])
            self.assertNotIn("AI 中文要点", self.radar.digest(NOW.date()))
            self.ai.run()
            self.assertEqual(post.call_count, 2)
            self.assertEqual(len(research_ranking(self.radar.entries(), NOW)), 1)

    def test_budget_reservation_without_daily_item_limits(self):
        self.enable(daily_tokens=1000)
        self.add("one")
        with patch("radar.personalization.requests.post") as post:
            self.assertEqual(self.ai.run()["status"], "budget")
            post.assert_not_called()
        config = self.ai.load()
        config["settings"].update(daily_tokens=20000)
        self.ai.save(**config)
        for i in range(5):
            self.add(str(i), title=f"GPU architecture {i}")
        with patch("radar.personalization.requests.post", side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run()["processed"], 6)
            self.assertEqual(self.ai.run()["processed"], 0)
            self.assertEqual(post.call_count, 1)
        self.assertEqual(self.ai.status()["items"], 6)

    def test_legacy_item_limit_and_previous_usage_do_not_stop_processing(self):
        self.enable(daily_tokens=1000000)
        stored = self.ai.stored()
        credential = stored['credential']
        stored['settings']['daily_items'] = 1
        self.ai.path.write_text(json.dumps(stored), encoding='utf-8')
        with self.ai.db() as db:
            db.execute("INSERT INTO calls(day,started,keys,items,charged,status) VALUES(?,?,?,?,?,?)",
                       (NOW.date().isoformat(), NOW.isoformat(), '[]', 500, 100, 'ok'))
        for i in range(3):
            self.add(str(i), title=f'GPU architecture new entry {i}')
        with patch('radar.personalization.requests.post', side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(), {'status': 'ok', 'processed': 3})
            self.assertEqual(post.call_count, 1)
        self.assertEqual(self.ai.status()['items'], 503)
        self.assertEqual(self.ai.status()['charged'], 250)
        self.assertNotIn('daily_items', self.ai.load()['settings'])
        self.assertNotIn('daily_items', self.ai.status())
        self.ai.save(**self.ai.load())
        self.assertNotIn('daily_items', self.ai.stored()['settings'])
        self.assertEqual(self.ai.stored()['credential'], credential)

    def test_missing_usage_keeps_reservation(self):
        config = self.enable()
        self.add("one")
        entry = self.radar.entries()[0]
        reserve = self.ai.reserve(self.ai.request_body([entry], config))
        with patch("radar.personalization.requests.post", side_effect=self.reply(usage=False)):
            self.ai.run()
        status = self.ai.status()
        self.assertEqual(status["charged"], reserve)
        self.assertEqual(status["estimated_calls"], 1)
        self.assertGreater(status["charged"], 0)

    def test_failure_retried_five_times_without_leaking_and_rules_remain(self):
        config = self.enable(daily_tokens=1000000)
        self.add("one")
        reserve = self.ai.reserve(self.ai.request_body(self.radar.entries(), config))
        with patch("radar.personalization.requests.post", side_effect=requests.Timeout("fake-test-key")) as post:
            self.assertEqual(self.ai.run()["status"], "error")
            self.assertIn("已重试 5 次仍失败", self.ai.status()["last"]["message"])
            self.assertIn("重试 5 次仍失败", self.ai.status()["last_result"]["message"])
            client = create_app(self.radar).test_client()
            for url in ("/", "/personalization"):
                self.assertIn("已重试 5 次仍失败", client.get(url).get_data(as_text=True))
            self.ai.run()
            self.assertEqual(post.call_count, 6)
        self.assertEqual(self.retry_sleep.call_args_list, [call(1), call(2), call(4), call(8), call(16)])
        self.assertNotIn("fake-test-key", json.dumps(self.ai.status()))
        self.assertEqual(research_ranking(self.radar.entries(), NOW), [])
        self.assertEqual(len(self.radar.entries()), 1)
        self.assertEqual(self.ai.status()["charged"], 6 * reserve)
        self.assertEqual(self.ai.status()["items"], 6)
    def test_retry_success_stops_and_caches_once(self):
        self.enable(daily_tokens=1000000)
        self.add("one")
        response = self.reply()(json=self.ai.request_body(self.radar.entries(), self.ai.load()))
        with patch("radar.personalization.requests.post", side_effect=[requests.Timeout(), Mock(status_code=503), response]) as post:
            self.assertEqual(self.ai.run(), {"status": "ok", "processed": 1})
            self.assertEqual(self.ai.run()["processed"], 0)
            self.assertEqual(post.call_count, 3)
            self.assertTrue(all(c.kwargs["json"] == post.call_args.kwargs["json"] for c in post.call_args_list))
        self.assertEqual(self.retry_sleep.call_args_list, [call(1), call(2)])
        self.assertIsNotNone(self.radar.entries()[0]["ai"])
        with self.ai.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cache").fetchone()[0], 1)
        self.assertEqual(self.ai.status()["items"], 3)

    def test_retry_fifth_can_succeed(self):
        self.enable(daily_tokens=1000000)
        self.add("one")
        response = self.reply()(json=self.ai.request_body(self.radar.entries(), self.ai.load()))
        with patch("radar.personalization.requests.post", side_effect=[requests.Timeout()] * 5 + [response]) as post:
            self.assertEqual(self.ai.run(), {"status": "ok", "processed": 1})
            self.assertEqual(post.call_count, 6)
        self.assertIsNotNone(self.radar.entries()[0]["ai"])

    def test_retry_failure_preserves_previously_completed_batch(self):
        self.enable(daily_tokens=1000000)
        for i in range(11):
            self.add(str(i), title=f"GPU inference architecture {i}")
        reply = self.reply()
        def respond(*args, **kwargs):
            if post.call_count > 1:
                raise requests.ConnectionError("fake-test-key")
            return reply(*args, **kwargs)
        with patch("radar.personalization.requests.post", side_effect=respond) as post:
            self.assertEqual(self.ai.run(), {"status": "error", "processed": 10})
            self.assertEqual(post.call_count, 7)
        self.assertEqual(sum(bool(e["ai"]) for e in self.radar.entries()), 10)

    def test_live_progress_and_request_duration_survive_success_and_retry(self):
        self.enable()
        self.add('one')
        reply = self.reply()
        snapshots = []
        def respond(*args, **kwargs):
            snapshots.append(self.ai.status()['progress'])
            if len(snapshots) == 1:
                raise requests.Timeout()
            return reply(*args, **kwargs)
        with patch('radar.personalization.requests.post', side_effect=respond):
            self.assertEqual(self.ai.run(), {'status': 'ok', 'processed': 1})
        self.assertEqual([p['attempt'] for p in snapshots], [1, 2])
        self.assertTrue(all(p['phase'] == 'request' and p['total'] == 1 and p['batch_items'] == 1 for p in snapshots))
        status = self.ai.status()
        self.assertFalse(status['running'])
        self.assertEqual(status['progress']['phase'], 'done')
        self.assertEqual(status['progress']['processed'], 1)
        with self.ai.db() as db:
            rows = db.execute('SELECT status,seconds FROM calls ORDER BY id').fetchall()
        self.assertEqual([r['status'] for r in rows], ['error', 'ok'])
        self.assertTrue(all(r['seconds'] is not None and r['seconds'] >= 0 for r in rows))

    def test_retries_respect_token_budget_without_item_limit(self):
        config = self.enable(daily_tokens=1000000)
        self.add("one")
        reserve = self.ai.reserve(self.ai.request_body(self.radar.entries(), config))
        config["settings"]["daily_tokens"] = reserve * 2
        self.ai.save(**config)
        with patch("radar.personalization.requests.post", side_effect=requests.Timeout()) as post:
            self.assertEqual(self.ai.run(), {"status": "budget", "processed": 0})
            self.assertEqual(post.call_count, 2)
        self.assertEqual(self.ai.status()["charged"], reserve * 2)
        config["settings"].update(daily_tokens=1000000)
        self.ai.save(**config)
        with patch("radar.personalization.requests.post", side_effect=requests.Timeout()) as post:
            self.assertEqual(self.ai.run(retry_failed=True), {"status": "error", "processed": 0})
            self.assertEqual(post.call_count, 6)
        self.assertEqual(self.ai.status()["items"], 8)

    def test_retry_stops_at_local_midnight(self):
        self.enable(daily_tokens=1000000)
        self.add("one")
        with patch("radar.personalization.requests.post", side_effect=requests.Timeout()) as post:
            self.retry_sleep.side_effect = lambda _: setattr(self.ai_now, "return_value", NOW + timedelta(days=1))
            self.assertEqual(self.ai.run(), {"status": "day_changed", "processed": 0})
            self.assertEqual(post.call_count, 1)

    def test_invalid_output_charged_but_not_cached(self):
        self.enable()
        self.add("one")
        with patch("radar.personalization.requests.post", side_effect=self.reply(score=101)) as post:
            self.assertEqual(self.ai.run()["status"], "error")
            self.assertEqual(post.call_count, 6)
        self.assertIsNone(self.radar.entries()[0]["ai"])
        self.assertEqual(self.ai.status()["charged"], 900)

    def test_explicit_retry_counts_again_and_success_is_still_cached(self):
        self.enable(daily_tokens=1000000)
        self.add("one")
        with patch("radar.personalization.requests.post", return_value=Mock(status_code=401)) as post:
            self.ai.run()
            self.assertEqual(post.call_count, 6)
        self.assertIn("HTTP 401", self.ai.status()["last"]["message"])
        with patch("radar.personalization.requests.post", side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(retry_failed=True)["processed"], 1)
            self.assertEqual(self.ai.run(retry_failed=True)["processed"], 0)
            self.assertEqual(post.call_count, 1)
        self.assertEqual(self.ai.status()["items"], 7)

    def test_non_object_response_is_handled_without_losing_rules(self):
        self.enable(daily_tokens=1000000)
        self.add("one")
        with patch("radar.personalization.requests.post", return_value=Mock(status_code=200, json=Mock(return_value=[]))):
            self.assertEqual(self.ai.run()["status"], "error")
        self.assertIsNone(self.radar.entries()[0]["ai"])

    def test_daily_budget_resets_in_local_timezone(self):
        config = self.enable()
        self.add("one")
        with patch("radar.personalization.requests.post", side_effect=self.reply()):
            self.ai.run()
        self.assertEqual(self.ai.status()["items"], 1)
        with patch("radar.personalization.utcnow", return_value=NOW.replace(hour=16, minute=1)):
            self.assertEqual(self.ai.status()["items"], 0)
            self.assertEqual(self.ai.status()["charged"], 0)
            self.assertEqual(self.ai.status()["day"], "2026-11-03")
            self.assertEqual(self.ai.candidates(self.radar.entries(), config)["cached"], 1)

    def test_output_ids_and_types_are_validated(self):
        for override in ({"id": True}, {"score": True}, {"decision": "delete"}, {"confidence": "certain"}, {"title": ""}):
            response = self.reply(**override)(json={"messages": [{}, {"content": '{"articles":[{"id":0}]}'}]})
            with self.assertRaises(ValueError):
                self.ai.validate_result(response.json(), 1)

    def test_skip_keeps_full_list_and_low_confidence_does_not_hide(self):
        self.enable()
        self.add("one")
        with patch("radar.personalization.requests.post", side_effect=self.reply(decision="skip")):
            self.ai.run()
        self.assertTrue(deprioritized(self.radar.entries()[0]))
        self.assertEqual(research_ranking(self.radar.entries(), NOW), [])
        self.assertEqual(self.radar.select(self.radar.entries(), NOW.date()), [])
        client = create_app(self.radar).test_client()
        self.assertNotIn('class="card ', client.get('/?view=all').get_data(as_text=True))
        self.assertEqual(len(BeautifulSoup(client.get('/?view=all&scope=all').data, 'html.parser').select('article.card')), 1)
        entry = self.radar.entries()[0]
        entry["ai"]["confidence"] = "low"
        self.assertFalse(deprioritized(entry))
        self.assertEqual(research_ranking([entry], NOW), [])

    def test_candidate_window_and_exploration(self):
        config = self.enable()
        for i in range(8):
            self.add(str(i), title=f"GPU scheduling architecture {i}", published=NOW - timedelta(days=3))
        self.add("fresh", title="New Kubernetes networking discussion", published=NOW)
        self.add("old", published=NOW - timedelta(days=10))
        self.add("future", published=NOW + timedelta(days=1))
        self.add("unknown", published=None)
        self.add("bump", title="Bump GPU driver")
        selected = self.ai.candidates(self.radar.entries(), config)["selected"]
        self.assertEqual(len(selected), 9)
        self.assertIn("fresh", [e["id"] for e in selected])
        self.assertFalse(set(e["id"] for e in selected) & {"old", "future", "unknown", "bump"})

    def test_ranking_run_respects_thirty_day_domestic_scope_and_reuses_cache(self):
        self.radar = self.make_radar([source(), source("domestic", ecosystem="国内生态")])
        self.ai = self.radar.personalizer
        config = self.enable()
        self.add("domestic-old", published=NOW - timedelta(days=20), feed=self.radar.sources[1]["url"])
        self.add("global", title="GPU design global")
        self.assertEqual(self.ai.candidates(self.radar.entries(), config)["eligible"], 1)
        with patch("radar.personalization.requests.post", side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(days=30, ecosystem="国内生态")["processed"], 1)
            articles = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])["articles"]
            self.assertEqual(len(articles), 1)
            self.assertEqual(articles[0]["source"], "domestic")
            self.assertEqual(self.ai.run(days=30, ecosystem="国内生态")["processed"], 0)
            self.assertEqual(post.call_count, 1)
        ranked = self.radar.select(self.radar.entries(), NOW.date(), 30, "国内生态")
        self.assertEqual([e["id"] for e in ranked], ["domestic-old"])

    def test_candidates_use_local_calendar_days_and_allow_low_keyword_scores(self):
        self.radar = self.make_radar([source(priority=1, topics=[])])
        self.ai = self.radar.personalizer
        config = self.enable()
        self.add("local-today", title="A systems mechanism", summary="A design to investigate",
                 published=NOW.replace(hour=0) - timedelta(hours=7))
        self.add("yesterday", title="An older systems mechanism", summary="A design",
                 published=NOW.replace(hour=0) - timedelta(hours=9))
        preview = self.ai.candidates(self.radar.entries(), config, days=1)
        self.assertEqual([e["id"] for e in preview["selected"]], ["local-today"])
        self.assertLess(preview["selected"][0]["score"], 12)

    def test_disabling_ai_does_not_show_previously_cached_ranks(self):
        config = self.enable()
        self.add("one")
        with patch("radar.personalization.requests.post", side_effect=self.reply()):
            self.ai.run()
        config["settings"]["enabled"] = False
        self.ai.save(**config)
        self.assertEqual(research_ranking(self.radar.entries(), NOW), [])
        self.assertEqual(len(self.radar.entries()), 1)

    def test_lock_blocks_second_run_and_settings_save(self):
        self.enable()
        with collection_lock(self.radar.data_dir / "personalization.lock"):
            self.assertEqual(self.ai.run()["status"], "busy")
            with self.assertRaises(ValueError):
                self.ai.save(**self.ai.load())

    def test_unsafe_endpoint_and_missing_setup_rejected(self):
        config = self.ai.load()
        for address in ("http://remote.example/v1", "https://user:password@remote.example", "https://remote.example?api_key=secret", "https://remote.example/chat/completions"):
            config["settings"]["base_url"] = address
            with self.assertRaises(ValueError):
                self.ai.save(**config)
        config["settings"].update(enabled=True, base_url="", model="")
        with self.assertRaises(ValueError):
            self.ai.save(**config)

    def test_profile_route_validation_csrf_and_secret_not_echoed(self):
        client = create_app(self.radar).test_client()
        self.assertEqual(client.post('/personalization', data={}).status_code, 403)
        self.assertEqual(client.post('/personalization/run').status_code, 403)
        soup = BeautifulSoup(client.get('/personalization').data, 'html.parser')
        token = soup.select_one('input[name="csrf"]')['value']
        data = {**self.ai.load()["profile"], **self.ai.load()["settings"], "csrf": token,
                "background": "系统研究生", "enabled": "1", "base_url": "https://model.example/v1", "model": "small",
                "api_key": "fake-test-key", "json_mode": "1", "automatic": "1"}
        self.assertEqual(client.post('/personalization', data=data).status_code, 303)
        html = client.get('/personalization').get_data(as_text=True)
        self.assertIn("系统研究生", html)
        self.assertNotIn("fake-test-key", html)
        self.assertEqual(self.ai.load()["profile"]["background"], "系统研究生")
        data["background"] = "x" * 201
        self.assertEqual(client.post('/personalization', data=data).status_code, 400)
        self.assertEqual(self.ai.load()["profile"]["background"], "系统研究生")

    def test_automatic_flag_and_cache_in_export(self):
        self.enable(automatic=False)
        self.add("one")
        with patch("radar.personalization.requests.post", side_effect=self.reply()) as post:
            self.assertEqual(self.ai.run(automatic=True)["status"], "disabled")
            post.assert_not_called()
            self.ai.run()
        digest = self.radar.digest(NOW.date())
        self.assertIn("AI 中文要点", digest)
        self.assertIn("与研究画像中的资源调度相关", digest)

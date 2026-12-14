from datetime import datetime, timedelta, timezone
import unittest

from radar.ranking import ranking_candidates, research_ranking

NOW = datetime(2026, 11, 2, 8, tzinfo=timezone.utc)


def item(id, ai_score=80, **changes):
    return {"id": id, "title": "GPU inference architecture", "date": NOW - timedelta(hours=4),
            "undated": False, "score": 24, "stage": "技术文章", "category": "项目", "summary": "GPU system abstract",
            "topics": ["推理服务"], "sources": [id], "source_id": id, "project": id,
            "ai": {"score": ai_score, "decision": "read", "confidence": "medium"},
            "url": f"https://example.org/{id}", **changes}


class RankingTest(unittest.TestCase):
    def test_publication_event_can_rank_older_preprint_without_rewriting_first_date(self):
        paper = item('conference', category='论文', date=NOW - timedelta(days=100),
                     publication_date=NOW - timedelta(days=2), first_seen=NOW - timedelta(days=3))
        self.assertEqual(ranking_candidates([paper], NOW, 'first'), [])
        self.assertEqual(len(research_ranking([paper], NOW, paper_scope='publication')), 1)
        self.assertEqual(len(research_ranking([paper], NOW, paper_scope='discovered')), 1)
        self.assertEqual(paper['date'], NOW - timedelta(days=100))
        self.assertNotIn('ranking_date', paper)
        paper['summary'] = ''
        self.assertEqual(ranking_candidates([paper], NOW, 'publication'), [])

    def test_ai_score_overrides_rule_score_keywords_age_and_article_type(self):
        candidates = [item("rules", ai_score=60, score=100, profile_boost=16),
                      item("personal", ai_score=96, title="A useful design", topics=[], score=0,
                           date=NOW - timedelta(days=20)),
                      item("paper", ai_score=75, category="论文", stage="预印本")]
        ranked = research_ranking(candidates, NOW)
        self.assertEqual([e["id"] for e in ranked], ["personal", "paper", "rules"])
        self.assertEqual([e["rank_score"] for e in ranked], [96, 75, 60])

    def test_only_current_confident_recommendations_receive_ranks(self):
        candidates = [item("pending", ai=None),
                      item("low", ai={"score": 99, "decision": "read", "confidence": "low"}),
                      item("uncertain", ai={"score": 99, "decision": "uncertain", "confidence": "high"}),
                      item("skip", ai={"score": 99, "decision": "skip", "confidence": "high"}),
                      item("weak", ai_score=49),
                      item("skim", ai={"score": 50, "decision": "skim", "confidence": "medium"})]
        self.assertEqual([e["id"] for e in research_ranking(candidates, NOW)], ["skim"])
        self.assertEqual(len(ranking_candidates(candidates, NOW)), 6)

    def test_excludes_future_undated_old_and_maintenance_before_model(self):
        candidates = [item("future", date=NOW + timedelta(seconds=1)), item("unknown", undated=True),
                      item("old", date=NOW - timedelta(days=50)), item("bump", title="Bump GPU driver dependency"),
                      item("owners", title="sig-scheduling: update owners aliases file"),
                      item("code", stage="代码变更"), item("docs", stage="社区文档变更"),
                      item("pre", stage="预发布版本"), item("patch", title="v0.5.53", category="版本")]
        self.assertEqual(ranking_candidates(candidates, NOW), [])
        self.assertEqual(research_ranking(candidates, NOW), [])
        major_minor = [item("minor", title="Release v1.1", category="版本"),
                       item("major", title="v2", category="版本"),
                       item("semver", title="v1.3.0", category="版本"),
                       item("rolling", title="Latest main", category="版本"),
                       item("year-only", title="Release 2026", category="版本")]
        self.assertEqual([e["id"] for e in ranking_candidates(major_minor, NOW)], ["minor", "major", "semver"])

    def test_equal_scores_use_date_then_stable_url_and_list_is_capped(self):
        candidates = [item(f"p-{i}", project="same", date=NOW - timedelta(hours=i)) for i in range(15)]
        ranked = research_ranking(candidates, NOW)
        self.assertEqual([e["id"] for e in ranked], [f"p-{i}" for i in range(10)])
        self.assertEqual([e["rank"] for e in ranked], list(range(1, 11)))
        ties = research_ranking([item("a"), item("b")], NOW)
        self.assertEqual([e["id"] for e in ties], ["b", "a"])

    def test_release_or_project_caps_do_not_override_ai_order(self):
        candidates = [item(str(i), ai_score=90 - i, title=f"v1.{i}.0", category="版本", project="same") for i in range(5)]
        ranked = research_ranking(candidates, NOW)
        self.assertEqual([e["rank_score"] for e in ranked], [90, 89, 88, 87, 86])

    def test_labels_only_come_from_title_and_small_list_is_not_padded(self):
        ranked = research_ranking([item("one", title="Release notes", summary="KV cache RDMA GPU sharing")], NOW)
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["signals"], [])
        self.assertEqual(research_ranking([item("tech", title="KV Cache routing architecture")], NOW)[0]["signals"],
                         ["KV Cache", "推理路由", "系统架构"])
        self.assertEqual(research_ranking([], NOW), [])


if __name__ == "__main__":
    unittest.main()

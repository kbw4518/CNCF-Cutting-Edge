"""Rank current profile assessments; unassessed articles never receive an AI rank."""

import re

from .topics import matches

BOARDS = (
    {"id": "papers", "title": "论文榜", "paper": True,
     "description": "会议论文、期刊论文与预印本，关注研究问题、系统机制和实验线索。"},
    {"id": "updates", "title": "技术与开源动态榜", "paper": False,
     "description": "技术博客、官方博客、开源项目、提案与重要版本进展。"},
)

SIGNALS = {
    "KV Cache": ("kv cache", "kv-cache", "kvcache"),
    "P/D 解耦": ("disaggregat", "prefill", "p/d", "解耦"),
    "推理路由": ("routing", "router", "路由"),
    "GPU 共享": ("gpu sharing", "gpu allocation", "gpu memory", "显存", "gpu 共享", "异构"),
    "调度与公平性": ("schedul", "fairness", "preemption", "调度", "抢占", "公平"),
    "弹性与扩缩容": ("autoscal", "elastic", "扩缩容", "弹性"),
    "拓扑与通信": ("topology", "rdma", "nccl", "拓扑", "通信"),
    "性能评测": ("benchmark", "performance", "latency", "throughput", "性能", "吞吐", "延迟"),
    "系统架构": ("architecture", "架构"),
    "数据与缓存": ("data cach", "dataset", "数据编排", "数据缓存"),
}

PAPER_SCOPES = {'first': '首次公开', 'publication': '正式出版 / 论文集上线', 'discovered': '近期收录 · 值得补读'}


def ranking_time(item, paper_scope='first'):
    if item['category'] == '论文':
        if paper_scope == 'discovered':
            return item['first_seen'], '首次收录时间（不代表新发表）'
        if paper_scope == 'publication':
            return item.get('publication_date'), item.get('publication_label', '正式出版日期')
    return (None if item['undated'] else item['date']), item.get('date_label', '发布时间')


def ranking_candidates(entries, now, paper_scope='first', require_summary=True):
    if paper_scope not in PAPER_SCOPES:
        raise ValueError('无效的论文时间口径')
    candidates = []
    for item in entries:
        if item.get('model_only'):
            continue
        ranking_date, label = ranking_time(item, paper_scope)
        if ranking_date is None:
            continue
        age = (now - ranking_date).total_seconds() / 86400
        if age < 0 or age > 31 or item['date'] > now or item["stage"] in ("预发布版本", "代码变更", "社区文档变更"):
            continue
        if require_summary and item['category'] == '论文' and not item.get('summary'):
            continue
        title = item["title"].casefold()
        if re.search(r"\b(bump|typo|backport|chore|aliases)\b|update\b.*\bowners?\b|修复错字|更新依赖", title):
            continue
        release = item["category"] == "版本"
        version = re.search(
            r"(?<!\d)(?:v(\d+)(?:\.(\d+))?(?:\.(\d+))?|(\d{1,3})\.(\d+)(?:\.(\d+))?)(?!\d)",
            title,
        ) if release else None
        patch = (version[3] if version[1] is not None else version[6]) if version else None
        if release and (not version or (patch is not None and patch != "0")):
            continue
        candidates.append({**item, 'ranking_date': ranking_date, 'ranking_date_label': label})
    return candidates


def research_ranking(entries, now, limit=10, paper_scope='first'):
    ranked = []
    for item in ranking_candidates(entries, now, paper_scope):
        result = item.get("ai")
        if not result or result["confidence"] == "low" or result["decision"] not in ("read", "skim") or result["score"] < 50:
            continue
        title = item["title"].casefold()
        signals = [label for label, terms in SIGNALS.items() if any(matches(title, term) for term in terms)]
        ranked.append({**item, "rank_score": result["score"], "signals": signals[:3],
                       "fresh": (now - item['ranking_date']).total_seconds() <= 86400})
    ranked.sort(key=lambda e: (e["rank_score"], e['ranking_date'], e["url"]), reverse=True)
    return [{**item, "rank": index} for index, item in enumerate(ranked[:limit], 1)]

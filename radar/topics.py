"""Explainable research relevance; this is a rule filter, not an LLM summary."""

import re
import unicodedata
import warnings
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

TOPICS = {
    "GPU 与调度": ("gpu", "dra", "dynamic resource allocation", "device plugin", "scheduling", "scheduler", "kueue", "volcano", "hami", "koordinator", "katalyst", "gang scheduling", "quota", "autoscaling", "异构", "调度", "显存", "资源分配"),
    "推理服务": ("inference", "serving", "vllm", "sglang", "llm-d", "kserve", "aibrix", "mooncake", "flexkv", "kvcache", "kv cache", "kv-cache", "prefill", "decode", "disaggregat", "推理", "模型服务", "缓存"),
    "AI Agent 系统": ("ai agent", "ai-agent", "llm agent", "llm-agent", "agentic", "agent runtime", "agent workload", "agent orchestration", "agent sandbox", "opensandbox", "multi-agent", "kagent", "agentgateway", "ai gateway", "mcp", "model context protocol", "durable execution", "warm pool", "microvm", "firecracker", "kata containers", "智能体"),
    "训练与作业": ("distributed training", "kubeflow", "kuberay", "ray cluster", "checkpoint", "training operator", "trainer", "训练", "作业", "容错", "数据编排"),
    "Kubernetes 上游": ("kubernetes", "k8s", "kubelet", "kep-", "kep ", "sig-node", "sig-scheduling", "containerd", "cgroup", "keda"),
    "网络与可观测性": ("rdma", "nccl", "ebpf", "cilium", "opentelemetry", "observability", "网络", "可观测"),
    "系统论文": (),
    "云原生生态": ("cncf", "cloud native", "云原生"),
}

QUESTIONS = {
    "GPU 与调度": "研究切入点：资源共享、隔离与公平性如何影响吞吐和任务等待时间？",
    "推理服务": "研究切入点：请求路由、缓存复用与扩缩容如何影响延迟和吞吐？",
    "AI Agent 系统": "研究切入点：Agent 多轮调用中的资源等待、执行隔离与调度如何影响任务完成时间和成本？",
    "训练与作业": "研究切入点：作业准入、弹性与故障恢复如何影响资源利用率？",
    "Kubernetes 上游": "阅读重点：设计动机、兼容性、限制条件与尚未解决的问题。",
    "网络与可观测性": "研究切入点：通信或观测开销是否构成分布式工作负载的瓶颈？",
    "系统论文": "阅读重点：问题假设、实验基线、复现材料与适用边界。",
    "云原生生态": "阅读重点：项目归属、成熟度变化与社区参与机会。",
}


@lru_cache(maxsize=8192)
def plain(value):
    if not value:
        return ""
    if "<" not in value and "&" not in value:
        return " ".join(value.split())
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)
        soup = BeautifulSoup(value, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return " ".join(soup.get_text(" ").split())


def safe_url(value):
    try:
        parts = urlsplit(value or "")
        _ = parts.port
        return value if parts.scheme in ("http", "https") and parts.hostname and not parts.username and not any(c.isspace() for c in value) else ""
    except ValueError:
        return ""


@lru_cache(maxsize=8192)
def canonical_url(value):
    value = safe_url(value)
    if not value:
        return ""
    parts = urlsplit(value)
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    if host in ("export.arxiv.org", "arxiv.org"):
        host = "arxiv.org"
        path = re.sub(r"v\d+$", "", path.replace("/pdf/", "/abs/").removesuffix(".pdf"))
    query = [(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith("utm_") and k.lower() not in ("ref", "fbclid", "gclid")]
    return urlunsplit(("https", host + (f":{parts.port}" if parts.port else ""), path, urlencode(sorted(query)), ""))


@lru_cache(maxsize=8192)
def title_key(title):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", title).casefold())


@lru_cache(maxsize=4096)
def _word_pattern(term):
    if re.fullmatch(r"[a-z0-9]+", term):
        return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])")
    return None


def matches(text, term):
    pattern = _word_pattern(term)
    return bool(pattern.search(text)) if pattern is not None else term in text


def classify(title, summary, source):
    title, text = title.casefold(), (title + " " + summary[:5000]).casefold()
    topics = list(source.get("topics", []))
    score = source.get("priority", 1) * 2
    for topic, terms in TOPICS.items():
        hits = [term for term in terms if matches(text, term)]
        if hits:
            if topic not in topics:
                topics.append(topic)
            score += min(8, len(hits) * 2) + min(8, sum(2 for term in hits if matches(title, term)))
    primary = next((t for t in topics if t in ("GPU 与调度", "推理服务", "AI Agent 系统", "训练与作业")), topics[0] if topics else "云原生生态")
    if source["category"] == "版本":
        score -= 2
    if any(term in title for term in ("webinar", "sponsor", "certification", "funding", "融资", "赞助", "认证考试")):
        score -= 15
    if any(term in title for term in ("benchmark", "architecture", "performance", "design", "架构", "性能", "设计")):
        score += 4
    # shortcut: relevance uses keywords, add semantic ranking only after measured false positives justify it.
    return {"topics": topics or ["云原生生态"], "primary_topic": primary, "score": score, "reason": QUESTIONS[primary]}

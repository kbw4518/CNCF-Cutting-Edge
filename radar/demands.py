"""Evidence-first research demand & grassroots signal discovery; independent of model ranking budget."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from urllib.parse import urlencode, urljoin, urlsplit
import xml.etree.ElementTree as ET

import requests

from .core import atomic_text, collection_lock, parse_time, utcnow
from .entry_cache import database_stamp
from .materials import checked_folder
from .topics import canonical_url, plain, safe_url

TOPICS = {
    'Agent 执行环境与资源管理': (
        r'agent.runtime|sandbox|microvm|firecracker|kata|gvisor|warm.pool|prewarm|cold.start|'
        r'admission|cpu.limit|memory.limit|resource.quota|isolation|overcommit|in.place.resize|'
        r'container.snapshot|criu|沙箱|微虚拟机|预热|冷启动|准入|资源配额|隔离|混部|超卖'
    ),
    'Agent 长任务与故障恢复': (
        r'durable|checkpoint|\brestore\b|recovery|deterministic.replay|replay|retr(?:y|ies)|'
        r'idempoten|long.running|state.persistence|actor.restart|side.effect|cancel|resume|'
        r'持久化|检查点|快照恢复|回放|恢复|重试|幂等|长任务|副作用|取消'
    ),
    'Agent 网关与多租户治理': (
        r'agentgateway|agent.gateway|\bmcp\b|model.context.protocol|gateway|authoriz|delegat|'
        r'oauth|rate.limit|fairness|fair.admission|session.routing|stateful.routing|multi.tenant|'
        r'tool.call|backpressure|blast.radius|网关|权限|委托授权|限流|公平|会话路由|多租户|工具调用|背压'
    ),
    '推理服务与性能支撑': (
        r'inference|kv.cache|prefix.cache|disaggregat|prefill|decode|latency|throughput|'
        r'ttft|tpot|\bslo\b|\bp99\b|\bp95\b|autoscal|推理|前缀缓存|延迟|吞吐|扩缩容|尾延迟'
    ),
    '其他线索': r'(?!)',
}
LEVELS = {'core': '核心相关', 'adjacent': '支撑参考', 'broad': '泛 AI 线索'}
KINDS = {
    'hn': 'HN 一线评论',
    'hn_story': 'HN 深度讨论串',
    'lobsters': 'Lobsters 系统讨论',
    'v2ex': 'V2EX 开发者讨论',
    'github_search': '跨项目讨论与提案',
    'discussion': 'GitHub Discussions',
    'discourse': '开发者论坛',
    'rss': '工程实践与风向',
    'github': 'GitHub Issue / 提案',
    'gitcode': 'GitCode Issue',
    'stackexchange': '开发者问答',
    'manual': '人工查看',
}
SIGNAL_TIERS = {
    'rumor': '网友谈论与小道消息',
    'discussion': '跨项目社区讨论',
    'practice': '生产瓶颈与复盘',
    'rfc': '架构提案与争议',
    'issue': '单项目问题备查',
}

TOPIC_PATTERNS = {k: re.compile(v, re.I) for k, v in TOPICS.items() if k != '其他线索'}
# In-process snapshot cache: keyed on (db stamp, enabled-sources hash, date window)
_view_cache: dict = {}

PROBLEM = re.compile(
    r'bottleneck|challenge|limitation|overhead|trade-?off|tension|contention|starvation|'
    r'fragmentation|thrashing|eviction|tail.latency|cold.start|blast.radius|noisy.neighbor|'
    r'backpressure|non-?determinis|side.effect|pain|workaround|hack|broken|flaw|gap|'
    r'proposal|\brfc\b|\bkep\b|\bsep\b|\bosep\b|architecture|fairness|slow|latency|'
    r'bug|issue|error|fail|unable|cannot|can.t|need|request|support|how\b|why\b|'
    r'瓶颈|挑战|不足|开销|权衡|矛盾|争用|饥饿|碎片|抖动|尾延迟|痛点|踩坑|折腾|缺陷|提案|架构|'
    r'问题|无法|失败|需求|希望|延迟|优化|难以',
    re.I,
)
RESEARCH_TENSION = re.compile(
    r'trade-?off|tension|bottleneck|contention|starvation|fragmentation|thrashing|eviction|'
    r'tail.latency|cold.start|warm.pool|blast.radius|noisy.neighbor|head.of.line|backpressure|'
    r'amplification|non-?determinis|deterministic.replay|side.effect|consistency|checkpoint|'
    r'snapshot|multi-?tenant|fairness|admission.control|overcommit|stateful|disaggregat|'
    r'isolation|delegat|semantic.gap|abstraction|'
    r'权衡|矛盾|瓶颈|争用|饥饿|碎片|抖动|逐出|尾延迟|冷启动|预热池|爆炸半径|多租户|公平|'
    r'准入|超卖|一致性|副作用|非确定性|回放|有状态|隔离|抽象',
    re.I,
)
GRASSROOTS_PAIN = re.compile(
    r'in production|at scale|we tried|we ran into|we ended up|dirty secret|nobody talks about|'
    r'duct.?tap|workaround|pain point|nightmare|ugly hack|fundamental|broken by design|'
    r'missing primitive|real problem|hard part|footgun|everybody is building|'
    r'生产环境|实际落地|踩坑|血泪|痛点|折腾|治标不治本|架构缺陷|通病|吐槽|小道消息|一线|真相',
    re.I,
)
PROPOSAL_MARKER = re.compile(
    r'\brfc\b|\bkep\b|\bsep\b|\bosep\b|design proposal|architecture proposal|enhancement proposal|'
    r'roadmap|specification|protocol design|abstraction|语义设计|架构提案|设计提案|演进提案',
    re.I,
)
AI = re.compile(
    r'\bai\b|\bllm\b|vllm|sglang|inference|agent|agentic|\bmcp\b|model.context.protocol|'
    r'sandbox|microvm|firecracker|durable.execution|gpu|kubernetes|\bk8s\b|serverless|container|'
    r'推理|大模型|智能体|沙箱|算力|云原生|容器',
    re.I,
)
NOISE_TITLE = re.compile(
    r'weekly meeting|community meeting|working group meeting|wg meeting|meeting notes|'
    r'bi-?weekly|office hours|release announcement|release v?\d+\.\d+|changelog|'
    r'who.*hir|hiring|job seeking|job seeker|freelancer|'
    r'会议纪要|例会|周会|双周会|招聘|求职|征文|广告|优惠券|拼车|合租|代充|封号',
    re.I,
)
BUG_OR_CHORE_LABEL = re.compile(
    r'^(?:bug|kind/bug|type:\s*bug|type/bug|good first issue|flake|kind/flake|kind/cleanup|'
    r'cleanup|chore|ci|area/ci|area/test|tests?|docs?|documentation|kind/documentation|'
    r'dependencies| trivial)$',
    re.I,
)
BUG_OR_CHORE_TITLE = re.compile(
    r'^\s*(?:bug|fix|hotfix|chore|ci|docs?|test|refactor|build|style|deps|nit)\s*[:(\[]|'
    r'^\s*\[(?:bug|fix|ci|doc|docs|documentation|build|installation|test|flake|chore)\]|'
    r'\b(?:typo|broken link|pip install|compile error|import error|nil pointer|nullpointer|'
    r'segfault|panic:|flaky test|version bump|bump [\w./-]+ from|missing timeout|'
    r'goroutine leak|connection leak|fd leak|silently (?:fail|drop|disconnect)|'
    r'non-leader .* requeue|add (?:a )?(?:lightweight )?simulator)\b',
    re.I,
)
SOLVED_SMALL_PR = re.compile(
    r'(?:first slice|pr|fix|patch) is ready for review:\s*#\d+|'
    r'closed by #\d+|fixed by #\d+|resolved in #\d+',
    re.I,
)


def excerpt(body):
    body = re.sub(r'```.*?(?:```|\Z)', '', body or '', flags=re.S)
    lines = [plain(s).strip(' #*-\t') for s in body.splitlines()]
    lines = [
        s for s in lines
        if len(s) > 18 and not re.search(
            r'no response|please describe|collect_env|pip list|environment information', s, re.I
        )
    ]
    return '\n'.join(lines[:18])[:2400]


def is_narrow_bug_or_plumbing(row):
    """Detect single-project bug reports, CI/docs chores, or small feature PRs with no research tension."""
    title = row.get('title') or ''
    labels = row.get('labels') or []
    if any(BUG_OR_CHORE_LABEL.search(str(lb).strip()) for lb in labels):
        if not PROPOSAL_MARKER.search(title):
            return True
    if BUG_OR_CHORE_TITLE.search(title):
        return True
    comments_text = '\n'.join(c.get('body', '') for c in (row.get('comments') or []))
    if SOLVED_SMALL_PR.search(comments_text) and not PROPOSAL_MARKER.search(title):
        return True
    return False


def _infer_signal_tier(row, source, narrow_bug):
    explicit = source.get('signal_tier')
    kind = source['kind']
    if explicit in SIGNAL_TIERS:
        if explicit == 'rfc' and kind in ('github', 'gitcode') and narrow_bug:
            return 'issue'
        return explicit
    if kind in ('hn', 'hn_story', 'lobsters', 'v2ex'):
        return 'rumor'
    if kind in ('discussion', 'discourse', 'stackexchange'):
        return 'discussion'
    if kind == 'github_search':
        return 'discussion' if source.get('search_type') == 'discussion' else 'rfc'
    if kind == 'rss':
        return 'practice'
    if kind in ('github', 'gitcode'):
        text = (row.get('title') or '') + '\n' + (row.get('body') or '')[:1200]
        if not narrow_bug and PROPOSAL_MARKER.search(text):
            return 'rfc'
        return 'issue'
    return 'issue'


def _classify_sig(source):
    return hashlib.md5(
        json.dumps(
            [
                _CLASSIFY_RULE_HASH,
                source['id'],
                source['kind'],
                source.get('name', ''),
                source.get('scope', ''),
                source.get('ecosystem', ''),
                source.get('proposal_only', False),
                source.get('signal_tier', ''),
                source.get('focus_topic', ''),
            ],
            ensure_ascii=False,
            sort_keys=True,
        ).encode('utf-8')
    ).hexdigest()[:16]


def classify(row, source):
    title = row['title']
    raw_body = row.get('body', '')
    comments = row.get('comments') or []
    # For thread-based community discussions (link posts / Ask HN / Lobsters / V2EX),
    # practitioner insight often lives inside the comment replies rather than an empty OP body.
    if source['kind'] in ('hn_story', 'lobsters', 'v2ex') and len(plain(raw_body).strip()) < 160 and comments:
        reply_snippets = [plain(c.get('body', '')).strip() for c in comments if len(plain(c.get('body', '')).strip()) > 30]
        if reply_snippets:
            raw_body = (raw_body.strip() + '\n\n' + '\n'.join(reply_snippets[:5])).strip()
    body = row['excerpt'] if 'excerpt' in row else excerpt(raw_body)
    if not body:
        return None, '缺少问题正文'
    if NOISE_TITLE.search(title):
        return None, '公告或运营内容'
    comments_excerpt = '\n'.join(plain(c.get('body', ''))[:500] for c in comments[:4])
    text = title + '\n' + body + ('\n' + comments_excerpt if comments_excerpt else '')
    topics = [key for key, pattern in TOPIC_PATTERNS.items() if pattern.search(text)]
    if source.get('focus_topic') and source['focus_topic'] not in topics:
        return None, '未命中渠道关注的问题类型'
    if source['kind'] in ('rss', 'hn', 'hn_story', 'lobsters', 'v2ex', 'stackexchange') and not (
        AI.search(text) and PROBLEM.search(text)
    ):
        return None, '未发现 AI 系统问题证据'
    if source['kind'] == 'rss' and not re.search(
        r'bottleneck|challenge|limitation|overhead|contention|trade-?off|suffer|lack|pain|'
        r'vulnerability|attack|isolation|escape|flaw|tension|starvation|cold.start|'
        r'难以|瓶颈|挑战|不足|开销|问题|无法|失效|受限|争用|权衡|痛点|隔离|冷启动',
        text,
        re.I,
    ):
        return None, '企业文章缺少明确问题或约束，不作需求证据'
    if source['kind'] == 'discourse' and (row.get('pinned') or not AI.search(text)):
        return None, '置顶公告或非目标话题'

    narrow_bug = is_narrow_bug_or_plumbing(row)
    tension_hits = len({m.group(0).casefold() for m in RESEARCH_TENSION.finditer(text)})
    if source.get('proposal_only'):
        if narrow_bug:
            return None, '单项目 Bug 或工程修补，非研究方向线索'
        if not PROPOSAL_MARKER.search(text) and tension_hits < 2:
            return None, '单项目局部功能或常规维护，不含跨系统研究矛盾'

    mechanism = bool(topics)
    level = (
        'core' if mechanism and source.get('scope') == 'core'
        else 'adjacent' if mechanism or source.get('scope') != 'broad'
        else 'broad'
    )
    if source.get('scope') == 'broad' and not mechanism:
        level = 'broad'

    signal_tier = _infer_signal_tier(row, source, narrow_bug)
    kind = '功能提议' if re.search(r'feature|request|proposal|\brfc\b|\bkep\b|\bsep\b|\bosep\b|enhancement|support|需求|建议|支持|提案', title, re.I) else '问题报告'
    if source['kind'] in ('discussion', 'discourse', 'stackexchange'):
        kind = '社区提问'
    elif source['kind'] == 'github_search':
        kind = '跨项目讨论' if source.get('search_type') == 'discussion' else '架构提案'
    elif source['kind'] == 'hn':
        kind = '用户反馈'
    elif source['kind'] in ('hn_story', 'lobsters', 'v2ex'):
        kind = '网友谈论'
    elif source['kind'] == 'rss':
        kind = '实践复盘'

    evidence_lines = [s for s in body.splitlines() if RESEARCH_TENSION.search(s) or GRASSROOTS_PAIN.search(s)]
    if not evidence_lines:
        evidence_lines = [s for s in body.splitlines() if PROBLEM.search(s)]
    evidence = (evidence_lines[0] if evidence_lines else body.splitlines()[0])[:600]
    reason = '命中：' + '、'.join(topics[:3]) if topics else '仅有模型或应用层线索，需人工核验研究价值'

    # Research-oriented browsing heuristic: rewards grassroots debate, cross-project tension,
    # and multi-objective trade-offs while penalizing single-repo bug/plumbing issues.
    tier_base = {'rumor': 26, 'discussion': 24, 'rfc': 25, 'practice': 22, 'issue': 12}[signal_tier]
    scope_bonus = 8 if level == 'core' else 4 if level == 'adjacent' else 0
    tension_count = min(4, tension_hits)
    grassroots_bonus = 6 if GRASSROOTS_PAIN.search(text) else 0
    discussion_bonus = min(6, (row.get('comment_count') or 0))
    open_bonus = 3 if row.get('state') in ('open', 'feedback', 'discussion') else 0
    bug_penalty = -22 if narrow_bug else 0
    priority = max(
        1,
        tier_base + scope_bonus + min(12, len(topics) * 3) + tension_count * 3
        + grassroots_bonus + discussion_bonus + open_bonus + bug_penalty,
    )

    return {
        **row,
        'source_id': source['id'],
        'source_name': source['name'],
        'channel_kind': source['kind'],
        'signal_tier': signal_tier,
        'signal_label': SIGNAL_TIERS[signal_tier],
        'narrow_bug': narrow_bug,
        'ecosystem': source['ecosystem'],
        'level': level,
        'topics': topics or ['其他线索'],
        'demand_kind': kind,
        'evidence': evidence,
        'reason': reason,
        'priority': priority,
        'excerpt': body,
        'evidence_status': '社区谈论与个体经验，需多源印证' if signal_tier == 'rumor' else '公开陈述，未独立复现',
        '_csig': _classify_sig(source),
    }, ''


_CLASSIFY_RULE_HASH = hashlib.sha256(
    json.dumps(
        [TOPICS, PROBLEM.pattern, RESEARCH_TENSION.pattern, GRASSROOTS_PAIN.pattern,
         PROPOSAL_MARKER.pattern, AI.pattern, NOISE_TITLE.pattern,
         BUG_OR_CHORE_LABEL.pattern, BUG_OR_CHORE_TITLE.pattern, SOLVED_SMALL_PR.pattern],
        ensure_ascii=False,
        sort_keys=True,
    ).encode('utf-8')
).hexdigest()[:16]


class DemandCollector:
    def __init__(self, radar):
        self.radar = radar
        self.config = json.loads((radar.config_path.parent / 'demand-sources.json').read_text(encoding='utf-8'))
        self.sources = self.config['sources']
        ids = set()
        for s in self.sources:
            if (
                not re.fullmatch(r'[a-z0-9-]+', s['id'])
                or s['id'] in ids
                or not safe_url(s['url'])
                or s['kind'] not in KINDS
                or s.get('scope') not in LEVELS
                or type(s.get('enabled')) is not bool
            ):
                raise ValueError('需求来源配置无效')
            if s['kind'] in ('github', 'discussion') and not re.fullmatch(r'[\w.-]+/[\w.-]+', s.get('repo', '')):
                raise ValueError('需求仓库配置无效')
            if s.get('endpoint') and not safe_url(s['endpoint']):
                raise ValueError('需求接口无效')
            if 'focus_topic' in s and s['focus_topic'] not in TOPICS:
                raise ValueError('需求渠道关注的问题类型无效')
            if 'signal_tier' in s and s['signal_tier'] not in SIGNAL_TIERS:
                raise ValueError('需求信号层级配置无效')
            ids.add(s['id'])
        self.database = radar.data_dir / 'demands.sqlite3'
        self.running = threading.Event()
        self._start_lock = threading.Lock()
        self._tls = threading.local()
        self.progress = ''
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.executescript(
                '''CREATE TABLE IF NOT EXISTS items (url TEXT PRIMARY KEY, source_id TEXT NOT NULL,
                updated TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS demand_source ON items(source_id,updated);
                CREATE TABLE IF NOT EXISTS channels (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs (started TEXT PRIMARY KEY, payload TEXT NOT NULL);'''
            )
        from .demand_brief import DemandBrief
        self.brief = DemandBrief(self)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def fetch(self, url, source, payload=None):
        endpoint = source.get('endpoint', source['url'])

        def origin(value):
            parts = urlsplit(value)
            return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80)

        allowed = {origin(endpoint)}
        if source.get('url') and safe_url(source['url']):
            allowed.add(origin(source['url']))
        if source['kind'] in ('github', 'discussion', 'github_search'):
            allowed = {('https', 'api.github.com', 443)}
        accept = (
            'application/rss+xml, application/atom+xml, application/xml, text/xml, */*'
            if source['kind'] == 'rss'
            else 'application/json'
        )
        headers = {'User-Agent': 'ResearchRadar/1.0 (public research demand discovery)', 'Accept': accept}
        pool = getattr(self._tls, 'sessions', None)
        for direct in (False, True):
            try:
                session_cm = nullcontext(pool[direct]) if pool is not None else requests.Session()
                with session_cm as session:
                    session.trust_env = not direct
                    current_url = url
                    for _ in range(4):
                        if not safe_url(current_url) or origin(current_url) not in allowed:
                            raise ValueError('需求链接超出渠道范围，需人工核验')
                        request_headers = dict(headers)
                        if origin(current_url) == ('https', 'api.github.com', 443) and os.environ.get('GITHUB_TOKEN'):
                            request_headers['Authorization'] = 'Bearer ' + os.environ['GITHUB_TOKEN']
                        with session.request(
                            'POST' if payload else 'GET',
                            current_url,
                            json=payload,
                            headers=request_headers,
                            timeout=(5, 20),
                            allow_redirects=False,
                            stream=True,
                        ) as response:
                            if response.is_redirect:
                                current_url = urljoin(current_url, response.headers['Location'])
                                continue
                            if response.status_code != 200:
                                raise ValueError(f'HTTP {response.status_code}，保留原渠道入口与历史记录')
                            chunks, size = [], 0
                            for chunk in response.iter_content(65536):
                                size += len(chunk)
                                if size > 8_000_000:
                                    raise ValueError('渠道响应超过 8 MB，本轮不覆盖历史记录')
                                chunks.append(chunk)
                            return b''.join(chunks).decode('utf-8', errors='replace')
                    raise ValueError('渠道重定向过多')
            except requests.RequestException as error:
                if direct:
                    raise ValueError(f'网络读取失败（{type(error).__name__}），保留历史记录') from None

    def github(self, source, since):
        rows, cursor, complete, scanned = [], None, False, 0
        if not os.environ.get('GITHUB_TOKEN'):
            if source['kind'] == 'discussion':
                raise ValueError('Discussions 结构化接口需要 GITHUB_TOKEN，可点击渠道主页人工查看')
            for page in range(1, 4):
                data = json.loads(
                    self.fetch(
                        f'https://api.github.com/repos/{source["repo"]}/issues?'
                        + urlencode({'state': 'all', 'sort': 'updated', 'direction': 'desc', 'per_page': 100, 'page': page}),
                        source,
                    )
                )
                if not isinstance(data, list):
                    raise ValueError('GitHub issue 列表结构变化')
                scanned += len(data)
                for n in data:
                    if 'pull_request' in n:
                        continue
                    rows.append({
                        'title': n['title'],
                        'url': n['html_url'],
                        'body': n.get('body') or '',
                        'created': n['created_at'],
                        'updated': n['updated_at'],
                        'state': n['state'],
                        'state_reason': n.get('state_reason') or '',
                        'labels': [x['name'] for x in n['labels']],
                        'comment_count': n['comments'],
                        'comments': [],
                        'comments_complete': not n['comments'],
                    })
                if len(data) < 100 or (data and parse_time(data[-1]['updated_at']) < since):
                    complete = True
                    break
            return rows, scanned, complete, '匿名 REST：过滤 PR；未读取评论正文'
        owner, repo = source['repo'].split('/')
        connection = 'issues' if source['kind'] == 'github' else 'discussions'
        fields = 'state stateReason labels(first:20){nodes{name}}' if connection == 'issues' else 'isAnswered category{name}'
        for _ in range(3):
            query = '''query($owner:String!,$repo:String!,$after:String){repository(owner:$owner,name:$repo){
                CONNECTION(first:50,after:$after,orderBy:{field:UPDATED_AT,direction:DESC}){totalCount
                nodes{title url body createdAt updatedAt author{login} FIELDS comments(last:4){totalCount nodes{body url createdAt author{login}}}}
                pageInfo{hasNextPage endCursor}}}}'''.replace('CONNECTION', connection).replace('FIELDS', fields)
            data = json.loads(
                self.fetch(
                    'https://api.github.com/graphql',
                    source,
                    {'query': query, 'variables': {'owner': owner, 'repo': repo, 'after': cursor}},
                )
            )
            if data.get('errors') or not data.get('data', {}).get('repository'):
                raise ValueError('GitHub GraphQL 未返回完整数据（权限、配额或项目接口），未覆盖历史记录')
            conn = data['data']['repository'][connection]
            nodes = conn['nodes']
            scanned += len(nodes)
            for n in nodes:
                cat = (n.get('category') or {}).get('name', '')
                labels = [x['name'] for x in n.get('labels', {}).get('nodes', [])]
                if cat:
                    labels.append(cat)
                rows.append({
                    'title': n['title'],
                    'url': n['url'],
                    'body': n.get('body') or '',
                    'author': (n.get('author') or {}).get('login', ''),
                    'created': n['createdAt'],
                    'updated': n['updatedAt'],
                    'state': n.get('state', 'answered' if n.get('isAnswered') else 'open').lower(),
                    'state_reason': (n.get('stateReason') or '').lower(),
                    'labels': labels,
                    'comment_count': n['comments']['totalCount'],
                    'comments': [
                        {
                            'body': c['body'],
                            'url': c['url'],
                            'created': c['createdAt'],
                            'author': (c.get('author') or {}).get('login', ''),
                        }
                        for c in n['comments']['nodes']
                    ],
                    'comments_complete': n['comments']['totalCount'] <= 4,
                })
            cursor = conn['pageInfo']['endCursor']
            if not conn['pageInfo']['hasNextPage'] or not nodes or parse_time(nodes[-1]['updatedAt']) < since:
                complete = True
                break
        return rows, scanned, complete, 'GraphQL：仅 issue / 讨论，附最近 4 条评论；评论可能不完整'

    def github_search(self, source, since):
        """Search across all GitHub repositories for open technical Discussions or architectural RFCs/KEPs/SEPs."""
        search_type = source.get('search_type', 'issue')
        since_day = since.date().isoformat()
        seen, rows, scanned = set(), [], 0
        if search_type == 'discussion':
            if not os.environ.get('GITHUB_TOKEN'):
                raise ValueError('跨项目 Discussions 检索需要 GITHUB_TOKEN')
            query_tpl = '''query($q:String!){search(query:$q,type:DISCUSSION,first:25){discussionCount
                nodes{... on Discussion{title url body createdAt updatedAt isAnswered author{login}
                repository{nameWithOwner} category{name}
                comments(last:4){totalCount nodes{body url createdAt author{login}}}}}}}'''
            for term in source.get('queries', []):
                q = f'{term} updated:>={since_day} sort:updated-desc'
                data = json.loads(self.fetch('https://api.github.com/graphql', source, {'query': query_tpl, 'variables': {'q': q}}))
                if data.get('errors') or 'search' not in (data.get('data') or {}):
                    raise ValueError('GitHub 跨项目讨论检索失败，保留历史记录')
                nodes = [n for n in data['data']['search'].get('nodes', []) if isinstance(n, dict) and n.get('url')]
                scanned += len(nodes)
                for n in nodes:
                    if n['url'] in seen:
                        continue
                    seen.add(n['url'])
                    repo_name = (n.get('repository') or {}).get('nameWithOwner', '')
                    cat = (n.get('category') or {}).get('name', '')
                    title = f'[{repo_name}] {n["title"]}' if repo_name and repo_name not in n['title'] else n['title']
                    rows.append({
                        'title': title,
                        'url': n['url'],
                        'body': n.get('body') or '',
                        'author': (n.get('author') or {}).get('login', ''),
                        'repo': repo_name,
                        'created': n['createdAt'],
                        'updated': n['updatedAt'],
                        'state': 'answered' if n.get('isAnswered') else 'open',
                        'state_reason': '',
                        'labels': [cat] if cat else [],
                        'comment_count': n['comments']['totalCount'],
                        'comments': [
                            {
                                'body': c['body'],
                                'url': c['url'],
                                'created': c['createdAt'],
                                'author': (c.get('author') or {}).get('login', ''),
                            }
                            for c in n['comments']['nodes']
                        ],
                        'comments_complete': n['comments']['totalCount'] <= 4,
                    })
            return rows, scanned, True, 'GitHub 全站跨仓库 Discussions 检索（每词最新 25 条，含最近 4 条评论）'

        # Cross-repo architectural RFC / KEP / SEP search
        if os.environ.get('GITHUB_TOKEN'):
            query_tpl = '''query($q:String!){search(query:$q,type:ISSUE,first:25){issueCount
                nodes{... on Issue{title url body createdAt updatedAt state stateReason author{login}
                repository{nameWithOwner} labels(first:15){nodes{name}}
                comments(last:4){totalCount nodes{body url createdAt author{login}}}}}}}'''
            for term in source.get('queries', []):
                q = f'{term} updated:>={since_day} sort:updated-desc'
                data = json.loads(self.fetch('https://api.github.com/graphql', source, {'query': query_tpl, 'variables': {'q': q}}))
                if data.get('errors') or 'search' not in (data.get('data') or {}):
                    raise ValueError('GitHub 跨项目提案检索失败，保留历史记录')
                nodes = [n for n in data['data']['search'].get('nodes', []) if isinstance(n, dict) and n.get('url')]
                scanned += len(nodes)
                for n in nodes:
                    if n['url'] in seen:
                        continue
                    seen.add(n['url'])
                    repo_name = (n.get('repository') or {}).get('nameWithOwner', '')
                    title = f'[{repo_name}] {n["title"]}' if repo_name and repo_name not in n['title'] else n['title']
                    rows.append({
                        'title': title,
                        'url': n['url'],
                        'body': n.get('body') or '',
                        'author': (n.get('author') or {}).get('login', ''),
                        'repo': repo_name,
                        'created': n['createdAt'],
                        'updated': n['updatedAt'],
                        'state': (n.get('state') or 'open').lower(),
                        'state_reason': (n.get('stateReason') or '').lower(),
                        'labels': [x['name'] for x in (n.get('labels') or {}).get('nodes', [])],
                        'comment_count': n['comments']['totalCount'],
                        'comments': [
                            {
                                'body': c['body'],
                                'url': c['url'],
                                'created': c['createdAt'],
                                'author': (c.get('author') or {}).get('login', ''),
                            }
                            for c in n['comments']['nodes']
                        ],
                        'comments_complete': n['comments']['totalCount'] <= 4,
                    })
            return rows, scanned, True, 'GitHub 全站跨仓库 RFC / KEP / SEP 提案检索（附最近 4 条讨论）'

        for term in source.get('queries', []):
            q = f'{term} updated:>={since_day}'
            url = 'https://api.github.com/search/issues?' + urlencode({'q': q, 'sort': 'updated', 'order': 'desc', 'per_page': 25})
            data = json.loads(self.fetch(url, source))
            items = data.get('items')
            if not isinstance(items, list):
                raise ValueError('GitHub REST 搜索返回异常')
            scanned += len(items)
            for n in items:
                if 'pull_request' in n or n['html_url'] in seen:
                    continue
                seen.add(n['html_url'])
                repo_name = '/'.join(n.get('repository_url', '').rsplit('/', 2)[-2:])
                title = f'[{repo_name}] {n["title"]}' if repo_name and repo_name not in n['title'] else n['title']
                rows.append({
                    'title': title,
                    'url': n['html_url'],
                    'body': n.get('body') or '',
                    'repo': repo_name,
                    'created': n['created_at'],
                    'updated': n['updated_at'],
                    'state': n['state'],
                    'state_reason': n.get('state_reason') or '',
                    'labels': [x['name'] for x in n.get('labels', [])],
                    'comment_count': n.get('comments', 0),
                    'comments': [],
                    'comments_complete': not n.get('comments'),
                })
        return rows, scanned, True, '匿名 REST 跨仓库 RFC 提案检索；未读取评论正文'

    def hn_stories(self, source, since):
        """Collect multi-comment Hacker News threads & Ask HN posts with their practitioner comment trees."""
        base = source.get('endpoint', 'https://hn.algolia.com/api/v1').rstrip('/')
        candidates = {}
        scanned = 0
        for term in source.get('queries', []):
            url = base + '/search_by_date?' + urlencode({
                'query': term,
                'tags': '(story,ask_hn)',
                'hitsPerPage': 25,
                'numericFilters': f'created_at_i>={int(since.timestamp())},num_comments>=3',
            })
            data = json.loads(self.fetch(url, source))
            hits = data.get('hits', [])
            scanned += len(hits)
            for h in hits:
                oid = str(h.get('objectID') or '')
                title = h.get('title') or ''
                if not oid or NOISE_TITLE.search(title):
                    continue
                candidates.setdefault(oid, h)
        # Prioritize the most actively debated threads within budget
        ordered = sorted(candidates.values(), key=lambda h: (h.get('num_comments') or 0, h.get('points') or 0), reverse=True)[:22]
        rows = []
        for h in ordered:
            oid = str(h['objectID'])
            detail = json.loads(self.fetch(f'{base}/items/{oid}', source))
            children = detail.get('children') or []
            extracted = []
            for child in children:
                txt = plain(child.get('text') or '').strip()
                if len(txt) > 60:
                    extracted.append({
                        'body': txt[:1800],
                        'url': f'https://news.ycombinator.com/item?id={child.get("id", oid)}',
                        'created': child.get('created_at') or h['created_at'],
                        'author': child.get('author') or '',
                    })
                for sub in (child.get('children') or [])[:2]:
                    stxt = plain(sub.get('text') or '').strip()
                    if len(stxt) > 80:
                        extracted.append({
                            'body': stxt[:1800],
                            'url': f'https://news.ycombinator.com/item?id={sub.get("id", oid)}',
                            'created': sub.get('created_at') or h['created_at'],
                            'author': sub.get('author') or '',
                        })
            # Rank replies by substantive systems/pain-point signal and length
            extracted.sort(
                key=lambda c: (bool(RESEARCH_TENSION.search(c['body'])), bool(GRASSROOTS_PAIN.search(c['body'])), min(900, len(c['body']))),
                reverse=True,
            )
            top_comments = extracted[:6]
            op_body = plain(detail.get('text') or h.get('story_text') or '').strip()
            ext_link = detail.get('url') or h.get('url') or ''
            if ext_link and not op_body:
                op_body = f'讨论原文链接：{ext_link}'
            total_comments = int(h.get('num_comments') or len(extracted))
            rows.append({
                'title': detail.get('title') or h.get('title') or '',
                'url': f'https://news.ycombinator.com/item?id={oid}',
                'body': op_body,
                'author': detail.get('author') or h.get('author') or '',
                'created': h['created_at'],
                'updated': h['created_at'],
                'state': 'feedback',
                'state_reason': '',
                'labels': ['Ask HN'] if (detail.get('title') or '').startswith('Ask HN') else [],
                'comment_count': total_comments,
                'comments': top_comments,
                'comments_complete': total_comments <= len(top_comments),
            })
        return rows, scanned, len(candidates) <= 22, 'HN 热议主帖与 Ask HN 讨论串，提取高信息量一线回复（最多 6 条）'

    def lobsters(self, source, since):
        """Collect systems-engineering discussions and full practitioner comment threads from Lobsters."""
        base = source.get('endpoint', 'https://lobste.rs').rstrip('/')
        stories = {}
        scanned = 0
        for idx, tag in enumerate(source.get('tags', ['ai', 'distributed', 'virtualization'])):
            if idx:
                time.sleep(1.0)
            data = json.loads(self.fetch(f'{base}/t/{tag}.json', source))
            if not isinstance(data, list):
                raise ValueError('Lobsters 标签接口结构变化')
            scanned += len(data)
            for st in data:
                sid = st.get('short_id')
                created = st.get('created_at')
                if not sid or not created or parse_time(created) < since:
                    continue
                if (st.get('comment_count') or 0) < 1 and not st.get('description_plain'):
                    continue
                hay = f"{st.get('title', '')} {' '.join(st.get('tags') or [])} {st.get('description_plain') or ''}"
                if AI.search(hay) or RESEARCH_TENSION.search(hay):
                    stories.setdefault(sid, st)
        ordered = sorted(stories.values(), key=lambda s: (s.get('comment_count') or 0, s.get('score') or 0), reverse=True)[:8]
        rows = []
        for idx, st in enumerate(ordered):
            if idx:
                time.sleep(0.8)
            sid = st['short_id']
            detail = json.loads(self.fetch(f'{base}/s/{sid}.json', source))
            raw_comments = detail.get('comments') or []
            parsed_comments = []
            latest_ts = st['created_at']
            for c in raw_comments:
                c_text = plain(c.get('comment_plain') or c.get('comment') or '').strip()
                if len(c_text) < 40:
                    continue
                c_user = c.get('commenting_user')
                username = c_user.get('username', '') if isinstance(c_user, dict) else str(c_user or '')
                c_time = c.get('updated_at') or c.get('created_at') or st['created_at']
                if parse_time(c_time) > parse_time(latest_ts):
                    latest_ts = c_time
                parsed_comments.append({
                    'body': c_text[:1800],
                    'url': c.get('url') or f'{base}/s/{sid}',
                    'created': c_time,
                    'author': username,
                })
            parsed_comments.sort(
                key=lambda c: (bool(RESEARCH_TENSION.search(c['body'])), bool(GRASSROOTS_PAIN.search(c['body'])), min(900, len(c['body']))),
                reverse=True,
            )
            top_comments = parsed_comments[:6]
            sub_user = detail.get('submitter_user')
            author = sub_user.get('username', '') if isinstance(sub_user, dict) else str(sub_user or '')
            op_body = plain(detail.get('description_plain') or detail.get('description') or '').strip()
            if detail.get('url') and not op_body:
                op_body = f"讨论原文链接：{detail['url']}"
            total_c = int(detail.get('comment_count') or len(raw_comments))
            rows.append({
                'title': detail.get('title') or st['title'],
                'url': detail.get('short_id_url') or f'{base}/s/{sid}',
                'body': op_body,
                'author': author,
                'created': st['created_at'],
                'updated': latest_ts,
                'state': 'feedback',
                'state_reason': '',
                'labels': list(detail.get('tags') or []),
                'comment_count': total_c,
                'comments': top_comments,
                'comments_complete': total_c <= len(top_comments),
            })
        return rows, scanned, len(stories) <= 8, 'Lobsters 系统社区话题及高价值工程师评论串'

    def v2ex(self, source, since):
        """Collect domestic developer discussions & deployment war stories from V2EX public JSON API."""
        base = source.get('endpoint', 'https://www.v2ex.com/api').rstrip('/')
        topics = {}
        scanned = 0
        for node in source.get('nodes', ['k8s', 'cloud', 'docker']):
            data = json.loads(self.fetch(f'{base}/topics/show.json?' + urlencode({'node_name': node}), source))
            if not isinstance(data, list):
                raise ValueError('V2EX 节点话题返回异常')
            scanned += len(data)
            for t in data:
                tid = t.get('id')
                touched = t.get('last_touched') or t.get('last_modified') or t.get('created')
                if not tid or not touched:
                    continue
                updated_iso = parse_time_from_epoch(int(touched))
                if parse_time(updated_iso) < since:
                    continue
                hay = f"{t.get('title') or ''}\n{t.get('content') or ''}"
                if NOISE_TITLE.search(t.get('title') or ''):
                    continue
                if AI.search(hay) and (PROBLEM.search(hay) or RESEARCH_TENSION.search(hay)):
                    topics.setdefault(tid, (t, updated_iso))
        ordered = sorted(topics.values(), key=lambda pair: (pair[0].get('replies') or 0), reverse=True)[:18]
        rows = []
        for t, updated_iso in ordered:
            tid = t['id']
            replies_count = int(t.get('replies') or 0)
            top_comments = []
            if replies_count > 0:
                rdata = json.loads(self.fetch(f'{base}/replies/show.json?' + urlencode({'topic_id': tid}), source))
                if isinstance(rdata, list):
                    valid_r = []
                    for r in rdata:
                        rtxt = plain(r.get('content') or '').strip()
                        if len(rtxt) > 20:
                            valid_r.append({
                                'body': rtxt[:1500],
                                'url': canonical_url(t.get('url') or f'https://www.v2ex.com/t/{tid}'),
                                'created': parse_time_from_epoch(int(r.get('created') or t['created'])),
                                'author': (r.get('member') or {}).get('username', ''),
                            })
                    valid_r.sort(
                        key=lambda c: (bool(RESEARCH_TENSION.search(c['body'])), bool(GRASSROOTS_PAIN.search(c['body'])), min(600, len(c['body']))),
                        reverse=True,
                    )
                    top_comments = valid_r[:5]
            node_title = (t.get('node') or {}).get('title') or (t.get('node') or {}).get('name') or ''
            rows.append({
                'title': t.get('title') or '',
                'url': canonical_url(t.get('url') or f'https://www.v2ex.com/t/{tid}'),
                'body': plain(t.get('content') or t.get('content_rendered') or ''),
                'author': (t.get('member') or {}).get('username', ''),
                'created': parse_time_from_epoch(int(t.get('created') or 0)),
                'updated': updated_iso,
                'state': 'feedback',
                'state_reason': '',
                'labels': [node_title] if node_title else [],
                'comment_count': replies_count,
                'comments': top_comments,
                'comments_complete': replies_count <= len(top_comments),
            })
        return rows, scanned, len(topics) <= 18, 'V2EX 节点公开话题与跟帖讨论；仅作一线体感信号，不作权威结论'

    def discourse(self, source, since):
        rows, scanned, complete = [], 0, False
        base = source['url'].rstrip('/')
        seen = set()
        if source.get('queries'):
            candidates = []
            for term in source['queries']:
                data = json.loads(
                    self.fetch(
                        base + '/search.json?' + urlencode({'q': term + ' after:' + since.date().isoformat() + ' order:latest'}),
                        source,
                    )
                )
                if (
                    data.get('errors')
                    or not isinstance(data.get('posts'), list)
                    or not isinstance(data.get('grouped_search_result'), dict)
                ):
                    raise ValueError('论坛检索目录结构变化或返回错误')
                topics = data.get('topics', [])
                if not isinstance(topics, list) or (data['posts'] and not topics):
                    raise ValueError('论坛检索未返回完整话题信息')
                candidates.extend(topics)
            scanned = len(candidates)
            pages = [(candidates, False)]
        else:
            pages = None
        for page in range(3):
            if pages is not None:
                if page:
                    break
                topics = pages[0][0]
            else:
                data = json.loads(self.fetch(base + '/latest.json?' + urlencode({'page': page}), source))
                topics = data['topic_list']['topics']
                scanned += len(topics)
            candidates = [
                t for t in topics
                if not t.get('pinned')
                and parse_time(t.get('last_posted_at') or t['created_at']) >= since
                and (source.get('focused') or AI.search(t['title']))
            ]
            for t in candidates:
                if t['id'] in seen:
                    continue
                seen.add(t['id'])
                detail = json.loads(self.fetch(base + '/t/' + str(t['id']) + '.json', source))
                posts = detail['post_stream']['posts']
                first = next((p for p in posts if p.get('post_number') == 1), None)
                if not first:
                    raise ValueError('论坛未返回首帖正文，不能只保存标题作为需求')
                url = base + '/t/' + str(t['id'])
                replies = [p for p in posts if p.get('post_number', 1) != 1][-4:]
                rows.append({
                    'title': t['title'],
                    'url': url,
                    'body': plain(first['cooked']),
                    'author': first.get('username', ''),
                    'created': t['created_at'],
                    'updated': t.get('last_posted_at') or t['created_at'],
                    'state': 'closed' if t.get('closed') else 'answered' if detail.get('accepted_answer') else 'open',
                    'state_reason': '',
                    'labels': [],
                    'comment_count': max(0, detail['posts_count'] - 1),
                    'comments': [
                        {
                            'body': plain(p['cooked']),
                            'url': url + '/' + str(p['post_number']),
                            'created': p['created_at'],
                            'author': p.get('username', ''),
                        }
                        for p in replies
                    ],
                    'comments_complete': detail['posts_count'] <= 5,
                })
            if pages is not None:
                break
            if not data['topic_list'].get('more_topics_url') or not topics:
                complete = True
                break
            unpinned = [t for t in topics if not t.get('pinned')]
            if unpinned and all(parse_time(t.get('last_posted_at') or t['created_at']) < since for t in unpinned):
                complete = True
                break
        return (
            rows,
            scanned,
            complete,
            '关键词首批检索结果，读取相关首帖与可见回复；非全站全集'
            if pages is not None
            else '最新话题最多 3 页，读取相关首帖及可见回复；非全站搜索',
        )

    def gitcode(self, source, since):
        from .demand_gitcode import parse_mindie
        rows, scanned, complete = [], 0, False
        for page in range(1, 6):
            data = parse_mindie(self.fetch(source['url'] + '?' + urlencode({'state': 'all', 'page': page}), source))
            if data['kind'] != 'list' or data['page'] != page:
                raise ValueError('GitCode 目录页码变化，不能视为完整目录')
            scanned += len(data['issues'])
            for issue in data['issues']:
                if parse_time(issue['updated_at']) < since:
                    continue
                detail = parse_mindie(self.fetch(issue['url'], source))
                if detail['kind'] != 'detail' or len(detail['issues']) != 1 or detail['issues'][0]['iid'] != issue['iid']:
                    raise ValueError('GitCode 详情与目录不一致')
                n = detail['issues'][0]
                rows.append({
                    'title': n['title'],
                    'url': n['url'],
                    'body': n['body'],
                    'created': n['created_at'],
                    'updated': n['updated_at'],
                    'state': 'open' if n['state'] == 'opened' else 'closed',
                    'state_reason': '',
                    'labels': [],
                    'comment_count': None,
                    'comments': [],
                    'comments_complete': False,
                })
            if not data['issues']:
                complete = True
                break
        return rows, scanned, complete, 'GitCode 主源最多5页，逐篇读取正文；未读取评论，非全量历史'

    def rss_or_atom(self, source):
        raw_xml = self.fetch(source['endpoint'], source)
        tree = ET.fromstring(raw_xml)
        rows = []
        if tree.tag == 'rss':
            items = tree.findall('.//item')
            for n in items:
                value = n.findtext('pubDate') or n.findtext('{http://purl.org/dc/elements/1.1/}date')
                date_source = 'RSS 发布时间'
                if not value:
                    match = re.search(r'/(20\d{2})/(\d{2})/(\d{2})/', n.findtext('link') or '')
                    if match and source['id'] == 'meituan-cases':
                        value = '-'.join(match.groups()) + 'T00:00:00+08:00'
                        date_source = '美团来源 URL 的日期（不含精确时刻）'
                stamp = (parse_time(value) if re.match(r'\d{4}-', value) else parsedate_to_datetime(value)) if value else None
                body = n.findtext('{http://purl.org/rss/1.0/modules/content/}encoded') or n.findtext('description') or ''
                rows.append({
                    'title': n.findtext('title') or '',
                    'url': n.findtext('link') or '',
                    'body': plain(body),
                    'created': stamp.isoformat() if stamp else '',
                    'updated': stamp.isoformat() if stamp else '',
                    'date_source': date_source if stamp else '来源未提供日期',
                    'state': 'feedback' if source.get('signal_tier') == 'rumor' else 'case',
                    'state_reason': '',
                    'labels': [],
                    'comments': [],
                    'comment_count': 0,
                    'comments_complete': False,
                })
            return rows, len(items), False, 'RSS 当前窗口，提取系统瓶颈与未决权衡；案例不直接等同未解决缺陷'

        atom_ns = '{http://www.w3.org/2005/Atom}'
        if tree.tag in (atom_ns + 'feed', 'feed'):
            ns = atom_ns if tree.tag.startswith('{') else ''
            entries = tree.findall(f'{ns}entry')
            for entry in entries:
                link_url = ''
                for link in entry.findall(f'{ns}link'):
                    rel = link.attrib.get('rel', 'alternate')
                    href = link.attrib.get('href', '')
                    if href and rel == 'alternate':
                        link_url = href
                        break
                    if href and not link_url:
                        link_url = href
                published_val = entry.findtext(f'{ns}published') or entry.findtext(f'{ns}updated') or ''
                updated_val = entry.findtext(f'{ns}updated') or published_val
                p_stamp = parse_time(published_val) if published_val else None
                u_stamp = parse_time(updated_val) if updated_val else p_stamp
                body = entry.findtext(f'{ns}content') or entry.findtext(f'{ns}summary') or ''
                rows.append({
                    'title': plain(entry.findtext(f'{ns}title') or ''),
                    'url': link_url,
                    'body': plain(body),
                    'created': p_stamp.isoformat() if p_stamp else '',
                    'updated': u_stamp.isoformat() if u_stamp else '',
                    'date_source': 'Atom 发布/更新时间' if u_stamp else '来源未提供日期',
                    'state': 'feedback' if source.get('signal_tier') == 'rumor' else 'case',
                    'state_reason': '',
                    'labels': [],
                    'comments': [],
                    'comment_count': 0,
                    'comments_complete': False,
                })
            return rows, len(entries), False, 'Atom 当前窗口，提取社区热议痛点与架构边界分析'

        raise ValueError('该地址没有返回 RSS/Atom，不能将 HTTP 200 视为采集成功')

    def source_rows(self, source, since):
        kind = source['kind']
        if kind == 'gitcode':
            return self.gitcode(source, since)
        if kind in ('github', 'discussion'):
            return self.github(source, since)
        if kind == 'github_search':
            return self.github_search(source, since)
        if kind == 'discourse':
            return self.discourse(source, since)
        if kind == 'rss':
            return self.rss_or_atom(source)
        if kind == 'hn_story':
            return self.hn_stories(source, since)
        if kind == 'lobsters':
            return self.lobsters(source, since)
        if kind == 'v2ex':
            return self.v2ex(source, since)
        if kind == 'hn':
            rows, scanned, complete, seen = [], 0, True, set()
            for term in source['queries']:
                for page in range(2):
                    url = source['endpoint'] + '?' + urlencode({
                        'query': term,
                        'tags': 'comment',
                        'hitsPerPage': 50,
                        'page': page,
                        'numericFilters': 'created_at_i>=' + str(int(since.timestamp())),
                    })
                    data = json.loads(self.fetch(url, source))
                    scanned += len(data['hits'])
                    for n in data['hits']:
                        item_url = 'https://news.ycombinator.com/item?id=' + str(n['objectID'])
                        if item_url in seen:
                            continue
                        seen.add(item_url)
                        rows.append({
                            'title': n.get('story_title') or 'AI 系统一线评论反馈',
                            'url': item_url,
                            'author': n.get('author') or '',
                            'body': plain(n.get('comment_text') or ''),
                            'created': n['created_at'],
                            'updated': n['created_at'],
                            'state': 'feedback',
                            'state_reason': '',
                            'labels': [],
                            'comments': [],
                            'comment_count': 0,
                            'comments_complete': False,
                        })
                    if page + 1 >= data.get('nbPages', 0):
                        break
                else:
                    complete = False
            return rows, scanned, complete, 'HN 一线评论检索；个体实战吐槽信号，需结合多源证据交叉印证'
        if kind == 'stackexchange':
            url = source['endpoint'] + '?' + urlencode({
                'order': 'desc',
                'sort': 'activity',
                'tagged': 'vllm',
                'site': 'stackoverflow',
                'filter': 'withbody',
                'pagesize': 100,
                'min': int(since.timestamp()),
            })
            data = json.loads(self.fetch(url, source))
            if 'items' not in data:
                raise ValueError('问答接口未返回目录')
            rows = [
                {
                    'title': plain(n['title']),
                    'url': n['link'],
                    'body': plain(n['body']),
                    'created': parse_time_from_epoch(n['creation_date']),
                    'updated': parse_time_from_epoch(n['last_activity_date']),
                    'state': 'answered' if n.get('is_answered') else 'open',
                    'state_reason': '',
                    'labels': n['tags'],
                    'comment_count': n.get('answer_count', 0),
                    'comments': [],
                    'comments_complete': False,
                }
                for n in data['items']
            ]
            return rows, len(rows), not data.get('has_more', False), 'vllm 标签当前窗口；记录回答数，不声称已采集回答正文'
        return [], 0, False, source.get('note', '')

    def collect(self, inside_collection=False, run_brief=True):
        gate = nullcontext(True) if inside_collection else collection_lock(self.radar.data_dir / 'collect.lock')
        with gate as acquired:
            if not acquired:
                return {'status': 'busy', 'new': 0, 'modified': 0}
            with collection_lock(self.radar.data_dir / 'demands.lock') as acquired:
                if not acquired:
                    return {'status': 'busy', 'new': 0, 'modified': 0}
                self.running.set()
                started, now = utcnow().isoformat(), utcnow()
                window_days = int(self.config.get('window_days', 60))
                since = now - timedelta(days=window_days)
                run = {'started': started, 'status': 'running', 'new': 0, 'modified': 0, 'ok': 0, 'failed': 0, 'sources': []}
                try:
                    enabled = [s for s in self.sources if s['enabled']]

                    def gather(source):
                        self.progress = '正在采集：' + source['name']
                        begin = utcnow()
                        sessions = {False: requests.Session(), True: requests.Session()}
                        self._tls.sessions = sessions
                        try:
                            raw, scanned, complete, note = self.source_rows(source, since)
                            kept, reasons = [], Counter()
                            for row in raw:
                                if not safe_url(row.get('url', '')) or not row.get('title'):
                                    reasons['缺少有效标题或链接'] += 1
                                    continue
                                if not row.get('updated'):
                                    reasons['来源未提供可核验日期'] += 1
                                    continue
                                updated = parse_time(row['updated'])
                                if updated < since or updated > now + timedelta(minutes=5):
                                    reasons[f'不在近 {window_days} 天活动窗口'] += 1
                                    continue
                                item, reason = classify(row, source)
                                if item:
                                    kept.append(item)
                                else:
                                    reasons[reason] += 1
                            return source, raw, kept, {
                                'status': 'ok',
                                'checked': utcnow().isoformat(),
                                'scanned': scanned,
                                'candidates': len(raw),
                                'kept': len({canonical_url(r['url']) for r in kept}),
                                'excluded': dict(reasons),
                                'scan_complete': complete,
                                'note': note,
                                'seconds': round((utcnow() - begin).total_seconds(), 2),
                            }
                        except (ValueError, KeyError, TypeError, ET.ParseError) as error:
                            return source, None, [], {
                                'status': 'error',
                                'checked': utcnow().isoformat(),
                                'error': str(error)[:250],
                                'seconds': round((utcnow() - begin).total_seconds(), 2),
                            }
                        finally:
                            self._tls.sessions = None
                            for sess in sessions.values():
                                sess.close()

                    with ThreadPoolExecutor(max_workers=4) as pool:
                        for source, raw, rows, health in pool.map(gather, enabled):
                            with self.db() as db:
                                old = db.execute('SELECT payload FROM channels WHERE id=?', (source['id'],)).fetchone()
                                previous = json.loads(old[0]) if old else {}
                                if health['status'] == 'error':
                                    health['last_success'] = previous.get('last_success', '')
                                    run['failed'] += 1
                                else:
                                    health['last_success'] = health['checked']
                                    run['ok'] += 1
                                    kept_urls = {canonical_url(item['url']) for item in rows}
                                    for observed in raw:
                                        observed_url = canonical_url(observed.get('url', ''))
                                        if observed_url and observed_url not in kept_urls:
                                            previous_item = db.execute(
                                                'SELECT payload FROM items WHERE source_id=? AND url=?',
                                                (source['id'], observed_url),
                                            ).fetchone()
                                            if previous_item and not excerpt(observed.get('body', '')) and not observed.get('comments'):
                                                saved = json.loads(previous_item[0])
                                                saved['refresh_warning'] = '本轮未取得正文，保留上次证据与状态；请核对原文。'
                                                db.execute(
                                                    'UPDATE items SET payload=? WHERE url=?',
                                                    (json.dumps(saved, ensure_ascii=False, sort_keys=True), observed_url),
                                                )
                                                health['retained_incomplete'] = health.get('retained_incomplete', 0) + 1
                                            else:
                                                db.execute(
                                                    'DELETE FROM items WHERE source_id=? AND url=?',
                                                    (source['id'], observed_url),
                                                )
                                    for item in rows:
                                        url = canonical_url(item['url'])
                                        if item.get('body') and len(item['body']) > 4200:
                                            item['body'] = item['body'][:4200]
                                        old_item = db.execute('SELECT payload FROM items WHERE url=?', (url,)).fetchone()
                                        if old_item and not item['comments'] and not item['comments_complete']:
                                            previous_item = json.loads(old_item[0])
                                            if previous_item.get('comments'):
                                                item['comments'] = previous_item['comments']
                                                item['comments_retained_from_previous'] = True
                                        value = json.dumps(item, ensure_ascii=False, sort_keys=True)
                                        if old_item is None or old_item[0] != value:
                                            run['new' if old_item is None else 'modified'] += 1
                                            db.execute(
                                                'INSERT OR REPLACE INTO items VALUES(?,?,?,?)',
                                                (url, source['id'], item['updated'], value),
                                            )
                                db.execute(
                                    'INSERT OR REPLACE INTO channels VALUES(?,?)',
                                    (source['id'], json.dumps(health, ensure_ascii=False)),
                                )
                            if raw is not None:
                                folder = checked_folder(
                                    self.radar.materials_root,
                                    'frontier/demand-' + source['id'] + '/' + now.strftime('%Y/%m'),
                                )
                                payload = {'source': source, 'checked': health['checked'], 'coverage': health, 'items': raw}
                                atomic_text(folder / 'raw.json', json.dumps(payload, ensure_ascii=False, indent=2))
                                atomic_text(
                                    folder / 'raw.md',
                                    '# ' + source['name'] + '\n\n' + '\n\n'.join(
                                        '# ' + r['title'] + '\nURL: ' + r['url'] + '\nUpdated: ' + r['updated'] + '\n\n' + r['body']
                                        for r in raw
                                    ),
                                )
                            run['sources'].append({'id': source['id'], **health})
                    cutoff_90d = (utcnow() - timedelta(days=90)).isoformat()
                    configured_ids = tuple(s['id'] for s in self.sources)
                    with self.db() as db:
                        db.execute('DELETE FROM items WHERE updated < ?', (cutoff_90d,))
                        if configured_ids:
                            placeholders = ','.join('?' for _ in configured_ids)
                            db.execute(f'DELETE FROM items WHERE source_id NOT IN ({placeholders})', configured_ids)
                            db.execute(f'DELETE FROM channels WHERE id NOT IN ({placeholders})', configured_ids)
                    if run_brief and self.config.get('brief_automatic', False):
                        try:
                            run['brief'] = self.brief.run(automatic=True)
                        except Exception:
                            run['brief'] = {'status': 'error', 'message': '需求中文整理失败，采集证据和上次精选已保留。'}
                    run.update(
                        status='partial' if run['failed'] or run.get('brief', {}).get('status') in ('error', 'budget') else 'ok',
                        finished=utcnow().isoformat(),
                    )
                    with self.db() as db:
                        db.execute('INSERT OR REPLACE INTO runs VALUES(?,?)', (started, json.dumps(run, ensure_ascii=False)))
                    atomic_text(self.radar.data_dir / 'demand-last-run.json', json.dumps(run, ensure_ascii=False, indent=2))
                    return run
                finally:
                    self.progress = ''
                    self.running.clear()

    def status(self):
        running = self.running.is_set()
        if not running:
            with collection_lock(self.radar.data_dir / 'demands.lock') as acquired:
                running = not acquired
        path = self.radar.data_dir / 'demand-last-run.json'
        brief = self.brief.status()
        progress = brief['progress']
        return {
            'running': running or brief['running'],
            'progress': progress or self.progress,
            'revision': (str(path.stat().st_mtime_ns) if path.exists() else '') + ':' + brief['revision'],
        }

    def start(self):
        with self._start_lock:
            if self.radar.is_collecting() or self.status()['running'] or self.radar.personalizer.running.is_set():
                return False
            threading.Thread(target=self.collect, daemon=True, name='demand-discovery').start()
            return True

    def view(self, include_items=True):
        db_stamp = database_stamp(self.database)
        enabled_cfg = [(s['id'], s.get('proposal_only', False), s.get('signal_tier', ''), s.get('focus_topic', '')) for s in self.sources if s.get('enabled')]
        source_hash = hashlib.md5(json.dumps(enabled_cfg, sort_keys=True).encode()).hexdigest()
        today = str(utcnow().date())
        cache_key = (db_stamp, source_hash, today, include_items)
        cached = _view_cache.get(cache_key)
        if cached is not None:
            return {**cached, **self.status()}
        window_days = int(self.config.get('window_days', 60))
        with self.db() as db:
            source_map_enabled = {s['id']: s for s in self.sources if s.get('enabled')}
            if include_items and source_map_enabled:
                since_str = (utcnow() - timedelta(days=window_days)).isoformat()
                placeholders = ','.join('?' for _ in source_map_enabled)
                rows = db.execute(
                    f'SELECT payload FROM items WHERE source_id IN ({placeholders}) AND updated >= ?',
                    (*source_map_enabled.keys(), since_str),
                ).fetchall()
                items = [json.loads(r[0]) for r in rows]
            else:
                items = []
            health = {r['id']: json.loads(r['payload']) for r in db.execute('SELECT * FROM channels')}
        since = utcnow() - timedelta(days=window_days)
        source_sigs = {sid: _classify_sig(src) for sid, src in source_map_enabled.items()}
        refreshed = []
        backfill = []
        for item in items:
            sid = item.get('source_id')
            if sid not in source_map_enabled or parse_time(item['updated']) < since:
                continue
            if item.get('_csig') == source_sigs[sid] and not item.get('refresh_warning'):
                refreshed.append(item)
                continue
            raw_item = {k: v for k, v in item.items() if k != 'excerpt'} if item.get('body') else item
            current, _ = classify(raw_item, source_map_enabled[sid])
            if current:
                if item.get('refresh_warning'):
                    current['refresh_warning'] = item['refresh_warning']
                refreshed.append(current)
                if not item.get('refresh_warning'):
                    backfill.append((json.dumps(current, ensure_ascii=False, sort_keys=True), canonical_url(current['url'])))
        if backfill and not self.running.is_set():
            try:
                with self.db() as db:
                    db.executemany('UPDATE items SET payload=? WHERE url=?', backfill)
                cache_key = (database_stamp(self.database), source_hash, today, include_items)
            except sqlite3.OperationalError:
                pass
        items = refreshed
        channels = [
            {
                **s,
                'health': health.get(s['id'], {}),
                'kind_label': KINDS[s['kind']],
                'signal_label': SIGNAL_TIERS.get(s.get('signal_tier', ''), ''),
            }
            for s in sorted(
                self.sources,
                key=lambda s: (
                    not s['enabled'],
                    s.get('signal_tier') not in ('rumor', 'discussion'),
                    s['kind'] == 'manual',
                    s['scope'] != 'core',
                ),
            )
        ]
        result = {
            'items': items,
            'channels': channels,
            'counts': Counter(r['level'] for r in items),
            'signal_counts': Counter(r['signal_tier'] for r in items),
            'topics': Counter(t for r in items for t in r['topics']),
            **self.status(),
        }
        _view_cache[cache_key] = result
        if len(_view_cache) > 4:
            del _view_cache[next(iter(_view_cache))]
        return result


def parse_time_from_epoch(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat()

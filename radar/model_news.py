"""Select first-party model developments for the calendar leaderboards."""

import re


BOARD = {'id': 'models', 'title': '模型动态榜'}
EXISTING_FAMILIES = {
    'openai-news': 'OpenAI', 'deepseek-news': 'DeepSeek',
    'qwen-blog': 'Qwen', 'ernie': 'ERNIE',
}
MODEL_NAME = r'gpt|claude|gemini|gemma|genie|deepseek|qwen|ernie|kimi|glm|llama|minimax|mistral|codestral|magistral|ministral|voxtral|devstral|grok|seedream|seedance|seedrealtime|seed|doubao'
MODEL = re.compile(r'(?<![a-z])(?:' + MODEL_NAME + r'|o[134]\b)(?![a-z])|豆包', re.I)
NAMED = re.compile(r'(?<![a-z])(?:' + MODEL_NAME + r'|豆包)[\s-]*(?:[a-z][\w]*[-\s]+){0,2}[vk]?\d+(?:\.\d+)*', re.I)
API_LOGS = {'gemini-api-notes', 'mistral-release-notes', 'grok-release-notes', 'deepseek-news'}
MODEL_DASHES = str.maketrans('\u2010\u2011\u2012\u2013\u2014\u2015\u2212', '-------')
RELEASE = re.compile(r'\b(?:introduc\w+|releas\w+|launch\w+|unveil\w+|debut\w+|announc\w+|available|open.weights?|open.sourc\w+)\b|发布|开源|上线|推出', re.I)
RELEASE_DESCRIPTION = re.compile(r'\b(?:we (?:are |officially )?(?:introduc\w+|releas\w+|launch\w+|open.sourc\w+)|(?:are|is) (?:now|officially) available)\b|正式发布|现已开源', re.I)
EVIDENCE = re.compile(r'\b(?:benchmarks?|evaluat\w*|pass@\d+|accuracy|outperform\w*|state.of.the.art|technical report|model card)\b|基准|评测|准确率|技术报告', re.I)
CAPABILITY = re.compile(r'\b(?:reasoning|coding|multimodal|context window|tool (?:use|calling|retrieval)|function calling|structured outputs?|image (?:generation|editing)|video generation|speech.to.speech|(?:voice|audio) (?:editing|transcri\w+)|inference|latency|throughput)\b|推理|多模态|上下文|工具调用|编程|时延|吞吐|语音编辑', re.I)
NOISE = re.compile(r'\b(?:partnership|funding|customer story|webinar|hiring|ipo|academy|register now)\b|融资|合作签约|招聘|活动报名', re.I)
PRODUCT = re.compile(r'\b(?:chatgpt for|gemini app|google search|android devices|claude code|(?:agent )?sdk|desktop app|workspace|plugin|wallet)\b', re.I)
MAINTENANCE = re.compile(r'\b(?:deprecat\w*|retir(?:e|ed|ement)|end of life|no longer served|migration guide|secrets manager)\b|下线|停用', re.I)
API = re.compile(r'\b(?:API|endpoint)\b|接口', re.I)
AVAILABILITY = re.compile(r'\b(?:available|preview|public beta|GA|roll(?:ed|ing) out|now supports?)\b|上线|现已支持|公测', re.I)
CHANGE = re.compile(r'\b(?:can now|now (?:supports?|allows?|uses?|can)|support\w*|updat\w+|improv\w+|upgrad\w*|add(?:s|ed)|increased)\b|支持|更新|升级|提升', re.I)
WEIGHTS = re.compile(r'\b(?:open.weights?|model weights|weights are|downloadable weights)\b|开放权重|权重公开', re.I)
MISTRAL_MODELS = re.compile(r'\b(?:mistral|codestral|magistral|ministral|voxtral|devstral)', re.I)


def model_event(item):
    family = item.get('model_family') or EXISTING_FAMILIES.get(item.get('source_id'))
    if not family or item.get('undated') or item.get('category') == '论文':
        return None
    title = item['title'].translate(MODEL_DASHES)
    summary = item.get('summary', '').translate(MODEL_DASHES)
    if item.get('model_repository'):
        return family, '官方模型仓库', 2
    if NOISE.search(title) or PRODUCT.search(title) or MAINTENANCE.search(title) or '/customer-stories/' in item['url']:
        return None
    body = title + ' ' + summary
    if not MODEL.search(body):
        return None
    official_log = item.get('source_id') in API_LOGS
    named_title = NAMED.search(title)
    if item.get('source_id') == 'mistral-release-notes' and named_title and not MISTRAL_MODELS.search(named_title[0]):
        return None
    release = RELEASE.search(title) or RELEASE_DESCRIPTION.search(summary)
    model_headline = named_title or re.search(r'\bnew (?:AI |language )?models?\b|新模型|大模型发布', title, re.I)
    if named_title and release and (WEIGHTS.search(title) or WEIGHTS.search(summary[:300])):
        return family, '权重公开', 4
    if official_log and NAMED.search(body) and (
            (named_title and AVAILABILITY.search(title) and (API.search(body) or not CAPABILITY.search(title))) or
            (API.search(title) and (AVAILABILITY.search(body) or release or RELEASE.match(summary)) and
             not re.search(r'\b(?:search|application) APIs?\b', title, re.I))):
        return family, 'API 上线', 3
    if model_headline and release:
        return family, '模型发布', 4
    if EVIDENCE.search(body) and CAPABILITY.search(body) and (MODEL.search(title) or 'benchmark' in title.casefold()):
        return family, '能力与评测', 2
    if CAPABILITY.search(title) and (MODEL.search(title) or official_log) and (
            CHANGE.search(body) or RELEASE.search(title) or AVAILABILITY.search(title)):
        return family, '能力更新', 2
    if official_log and named_title and CHANGE.search(title) and (CAPABILITY.search(summary) or EVIDENCE.search(body)):
        return family, '能力更新', 1
    return None


def model_board(entries, limit=10):
    ranked = []
    for item in entries:
        if event := model_event(item):
            family, event_type, priority = event
            ranked.append({**item, 'model_family': family, 'model_event': event_type, 'model_priority': priority})
    ranked.sort(key=lambda e: (e['model_priority'], e['date'], e['url']), reverse=True)
    return {**BOARD, 'count': len(ranked),
            'ranking': [{**item, 'rank': rank} for rank, item in enumerate(ranked[:limit], 1)]}


def model_markdown(entries, zone):
    models = model_board(entries)
    lines = [f"## {models['title']}", '']
    for item in models['ranking']:
        title = re.sub(r'([\\\x60*{}\[\]<>#])', r'\\\1', item['title'])
        lines += [f"### {item['rank']}. [{title}](<{item['url']}>)", '',
                  f"{item['model_family']} · {item['model_event']} · {item['date'].astimezone(zone):%Y-%m-%d}",
                  '', item['summary'], '']
    return lines

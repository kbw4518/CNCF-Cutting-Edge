"""Reversible reading filters over saved AI assessments; topics only explain exclusions."""

from functools import lru_cache
import re


EXCLUSION_TOPICS = {
    'hardware': ('芯片架构与存储器件', ('microarchitecture', 'processor', 'dram', 'nand', 'rowhammer', 'row disturbance',
        'read disturbance', 'hardware peripheral', 'hardware description', 'hardware code', 'hdl', 'rtl', 'qubit', 'qubits',
        'quantum', 'risc-v', 'sunway', 'cpu', 'chips', 'cgra', 'cgras', 'processing-using-memory', '片上', '芯片', '闪存内部')),
    'network': ('通用网络与内容传输', ('wireless', 'wlan', 'wlans', 'wi-fi', '5g', '6g', 'cellular', 'wan', 'bgp', 'routing',
        'congestion control', 'traffic engineering', 'optical', 'cdn', 'video streaming', 'video conferencing', 'tcp', 'ipv6',
        'dns', 'anycast', 'peering', 'ixp', 'nic', 'nics', 'rfid', 'backscatter', 'bluetooth', 'ble', 'mmwave', 'ofdm',
        'internet', 'networking', 'network research', 'network traffic', 'dc networks', 'data plane', 'packet', 'packets',
        'video encoder', 'video playback', 'live streaming', '实时通信',
        '网络拥塞', '广域网', '无线', '视频传输')),
    'security': ('密码学、安全与隐私', ('cryptography', 'cryptographic', 'privacy', 'private set', 'private information',
        'secure multiparty', 'secure computation', 'zero-knowledge', 'certificate', 'revocation', 'side-channel', 'security',
        'memory protection', 'trustzone', 'nids', 'drm', 'jailbreak', 'access-control', 'threat', 'threats', 'homomorphic encryption',
        'traffic analysis attacks', 'succinct proofs', 'rpki', '隐私', '密码', '证书')),
    'consensus': ('共识协议与账本', ('byzantine', 'bft', 'consensus', 'ledger', 'blockchain', '共识', '拜占庭', '账本')),
    'software': ('编译器、语言与程序验证', ('compiler', 'compilers', 'programming language', 'type system', 'regular types',
        'fuzzing', 'fuzzer', 'smt solver', 'binary rewriting', 'formally verified', 'verification', 'compilation',
        'llvm', 'static analysis', 'tokenization', 'binary translation', 'binary translator', 'bug-finding',
        '编译器', '类型系统', '程序验证', '模糊测试')),
    'runtime': ('操作系统、内存与运行时', ('memory allocator', 'memory allocation', 'memory objects', 'memory consistency',
        'library os', 'virtual memory', 'vm introspection', 'instruction caching', 'instrumentation', 'profiling',
        'garbage collection', 'operating system', 'os interfaces', 'radix tree', 'lock-free',
        '操作系统', '内存分配', '虚拟内存', '运行时')),
    'storage': ('数据库与通用存储机制', ('database', 'dbms', 'transaction', 'transactions', 'transactional', 'query optimization', 'sql', 'storage',
        'ssd', 'ssds', 'file system', 'filesystem', 'filesystems', 'data placement', 'data deduplication', 'graph pattern',
        'compression', '数据库', '存储', '文件系统')),
    'algorithm': ('模型算法与学习理论', ('quantization-aware training', 'quantization aware training', 'gradient estimation',
        'federated learning', 'federated large language', 'bandit', 'bandits', 'model accuracy', 'sycophancy', 'rlvr',
        '模型精度', '训练算法', '学习理论', '联邦学习')),
    'application': ('终端设备与特定应用', ('mobile device', 'on-device', 'drone', 'drones', 'vr', 'virtual reality',
        'augmented reality', 'rendering', 'gaussian splatting', 'cloud gaming', 'genomic', 'edge device', 'extreme edge',
        'smart spaces', 'particle', 'satellite', 'satellites', 'web pages', 'ios', 'edge neural networks',
        'telepresence', 'radiation', '端侧', '移动设备', '无人机')),
}


def _topic_regex(terms):
    parts = [
        (r'(?<![a-z0-9])' + re.escape(term) + r'(?![a-z0-9])')
        if re.fullmatch(r'[a-z0-9]+', term) else re.escape(term)
        for term in terms
    ]
    return re.compile('|'.join(parts))


_TOPIC_MATCHERS = {
    key: (label, _topic_regex(terms), terms)
    for key, (label, terms) in EXCLUSION_TOPICS.items()
}


@lru_cache(maxsize=4096)
def _excluded_topic_cached(title, ai_summary, summary):
    # Prefer the title; generic terms deep in an abstract should not decide the main topic.
    for origin, text in (('标题', title), ('已有 AI 技术摘要', ai_summary), ('原始摘要', summary)):
        text = text.casefold()
        best, evidence = '', []
        for key, (_, pattern, terms) in _TOPIC_MATCHERS.items():
            found = pattern.findall(text)
            if not found:
                continue
            found_set = set(found)
            hits = [term for term in terms if term in found_set]
            if len(hits) > len(evidence):
                best, evidence = key, hits
        if best and (origin != '原始摘要' or len(evidence) >= 2):
            return {'topic': best, 'label': EXCLUSION_TOPICS[best][0], 'evidence': '、'.join(evidence), 'origin': origin}
    return {'topic': 'other', 'label': '其他主题 / 待人工归类', 'evidence': '', 'origin': ''}


def excluded_topic(item):
    return dict(_excluded_topic_cached(item['title'], item['ai']['summary'], item['summary']))


def screen_paper(item):
    result = item['ai']
    if result['decision'] == 'uncertain' or result['confidence'] == 'low':
        return {'state': 'review'}
    if result['decision'] == 'skip' and result['score'] < 50:
        return {'state': 'excluded', **excluded_topic(item)}
    return {'state': 'kept'}

"""Extract explicitly labelled PDF abstracts locally, never invent missing text."""

import json
import re
import unicodedata

from .topics import plain, title_key

HEADER = '<!-- Generated from PDFs by Research Radar; edit papers.md instead. -->'


def normalized(text):
    return unicodedata.normalize('NFKC', text or '').replace('\u00ad', '')


def extract_paper(path, papers):
    from pypdf import PdfReader
    if path.is_symlink() or path.stat().st_size > 50_000_000:
        raise ValueError('不读取符号链接或超过 50 MB 的 PDF')
    pdf = PdfReader(path)
    if pdf.is_encrypted and not pdf.decrypt(''):
        raise ValueError('PDF 有密码，无法提取')
    text = normalized('\n'.join(page.extract_text() or '' for page in pdf.pages[:2]))
    doi_match = re.search(r'(?:Digital Object Identifier\s*|https?://doi\.org/)(10\.\d{4,9}/[^\s<>]+)', text, re.I)
    doi = doi_match[1].rstrip('.,;)').lower() if doi_match else ''
    title = plain(normalized((pdf.metadata or {}).get('/Title', '')))
    by_doi = [p for p in papers if doi and p['paper'].get('doi', '').lower() == doi]
    by_title = [p for p in papers if title and title_key(normalized(p['title'])) == title_key(title)]
    matches = by_doi or by_title
    if len(matches) > 1:
        raise ValueError('PDF 对应多个目录条目，需手动核对 DOI')
    if by_doi and by_title and by_doi[0]['id'] != by_title[0]['id']:
        raise ValueError('PDF 标题与 DOI 对应不同论文，需人工核对')
    if by_doi and not by_title and title_key(normalized(by_doi[0]['title'])) not in title_key(text[:3000]):
        raise ValueError('PDF 首页标题与 DOI 对应目录不一致，需人工核对')
    if matches:
        # Preserve the exact catalogue title, including scientific notation.
        title = matches[0]['title']
        doi = doi or matches[0]['paper'].get('doi', '')
    elif not title or title_key(title) not in title_key(text[:3000]):
        raise ValueError('无法从首页核实论文标题，请用 Markdown 补充')
    abstract = re.search(r'(?:^|\n)\s*Abstract\s*(?:[—–:\-]\s*|\n)(.+?)'
                         r'(?=\n\s*(?:Index\s+Terms\b|Keywords\b|CCS\s+CONCEPTS\b|'
                         r'ACM\s+Reference\s+Format\b|(?:[1I]+[.\s]+)?INTRODUCTION\b))', text, re.S | re.I)
    summary = ''
    if abstract:
        summary = re.sub(r'(?<=\w)-[ \t]*\n[ \t]*(?=\w)', '', abstract[1])
        summary = re.sub(r'\s+', ' ', summary).strip()
        if len(summary) < 100 or len(summary) > 20000:
            summary = ''
    return {'id': matches[0]['id'] if matches else '', 'file': path.name, 'title': title, 'doi': doi, 'summary': summary,
            'url': 'https://doi.org/' + doi if doi else '',
            'error': '' if summary else '未找到独立、可验证的摘要；已保留 PDF，未用正文或 AI 代写摘要'}


def extract_folder(folder, papers, ignored_papers=()):
    from .core import atomic_text
    paths = sorted(folder.glob('*.pdf'))
    output = folder / 'pdf-extracted.md'
    if not paths:
        if output.exists() and output.read_text(encoding='utf-8').startswith(HEADER):
            output.unlink()
        return []
    results, lines = [], [HEADER, '']
    ignored = {p['id']: p['catalogue_exclusion'] for p in ignored_papers}
    report = ['# PDF 提取记录', '', '本地提取；保留原文件；未提供独立摘要的文献不会用正文替代。', '']
    for path in paths:
        try:
            result = extract_paper(path, papers)
            if result['id'] in ignored:
                result.update(ignored=True, ignore_reason=ignored[result['id']]['reason'], error='')
        except Exception as error:
            result = {'file': path.name, 'error': str(error)[:400]}
        results.append(result)
        report += [f"## {result.get('title') or path.name}", '', f"文件：{path.name}",
                   f"DOI：{result.get('doi', '')}",
                   '已忽略：' + result['ignore_reason'] if result.get('ignored') else result.get('error') or '已提取正式摘要。', '']
        if result.get('summary') and not result.get('ignored'):
            lines += [f"# {result['title']}", '', f"DOI: {result['doi']}" if result['doi'] else '',
                      f"URL: {result['url']}" if result['url'] else '', f"PDF: {path.name}", '',
                      '## 摘要', result['summary'] or '待补充', '']
    if any(r.get('summary') and not r.get('ignored') for r in results):
        atomic_text(output, '\n'.join(lines))
    elif output.exists() and output.read_text(encoding='utf-8').startswith(HEADER):
        output.unlink()
    atomic_text(folder / 'pdf-report.md', '\n'.join(report))
    atomic_text(folder / 'pdf-extraction.json', json.dumps(results, ensure_ascii=False, indent=2))
    return [f"{r['file']}：{r['error']}" for r in results if r.get('error')]

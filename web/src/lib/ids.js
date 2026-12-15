export function idInfo(id) {
  let m = id.match(/^PMID (\d+)$/);
  if (m) return { url: `https://pubmed.ncbi.nlm.nih.gov/${m[1]}/`, site: 'PubMed' };
  if (/^ENSG\d+$/.test(id)) return { url: `https://www.ensembl.org/id/${id}`, site: 'Ensembl' };
  if (/^(MONDO|EFO|Orphanet|HP)_?\d+$/.test(id)) return { url: `https://platform.opentargets.org/disease/${id}`, site: 'Open Targets' };
  return { url: '', site: '来源不明' };
}

const anchor = (id, text) => {
  const { url } = idInfo(id);
  if (!url) return text;
  return `<a class="id-link" href="${url}" target="_blank" rel="noopener">${text}</a>`;
};

/* 答案正文里的标识符直接链到原页面，口径与台账一致：PMID / ENSG / MONDO·EFO */
export function linkifyIds(html) {
  return html
    .replace(/\bPMID\s*[:：]?\s*(\d{1,9})\b/g, (m, num) => anchor(`PMID ${num}`, m))
    .replace(/\bENSG\d{11}\b/g, m => anchor(m, m))
    .replace(/\b(?:MONDO|EFO|Orphanet|HP)_\d+\b/g, m => anchor(m, m));
}

/* 引用解析：先认人读的名字，再退回站点名。
   顺序是答案正文、台账 snippet、站点兜底——台账常有标题，答案里常有基因符号和疾病名 */
const GENE = '[A-Z][A-Z0-9.-]{1,14}';
const GENE_RE = new RegExp(`^${GENE}$`);
const GENE_LIKE_RE = /^[A-Z][A-Z0-9.-]{3,14}$/;
const DISEASE_NAME = '[A-Za-z\\u4e00-\\u9fa5][^（(，,。；;:：|、]{0,48}';
const QUALIFIERS = new Set([
  'familial', 'late-onset', 'early-onset', 'sporadic', 'juvenile', 'adult', 'childhood',
  '家族性', '晚发型', '早发型', '散发性', '青少年型', '成年型',
]);
const LABELS = new Set(['名称检索', '同上', '结论', '证据', '方法', '来源', '靶点', '疾病', '基因', '备注', '查询', '结果']);

const STOP_PREFIX = /^(?:是|与|和|及|或|在|为|有|也|但|而|这|该|其|即|将|把|被|由|从|对|向|于|的|了|着|过|地|得|关联|存在|提示|说明|显示|表明|因此|所以|但是|然而|同时|此外|若|如果|由于|因为|通过|根据|对于|关于)/;
const STOP_EN = /^(?:is|are|was|were|and|or|with|in|on|at|to|of|for|from|the|a|an|has|have|shows?|associated)\b/i;

const clean = s => String(s || '').replace(/\s+/g, ' ').trim();
const titleCase = s => (/^[a-z]/.test(s) ? s[0].toUpperCase() + s.slice(1) : s);
const isQualifier = s => QUALIFIERS.has(String(s || '').toLowerCase());
const notGene = s => /^(?:ID|PMID|ENSG|MONDO|EFO|ORPHA)$/.test(s);
export const joinName = (a, b) => (/[\u4e00-\u9fa5]/.test(a) && /[\u4e00-\u9fa5]/.test(b) ? `${a}${b}` : `${a} ${b}`);

function ledgerCells(snippet) {
  return String(snippet || '').split('\t').map(s => s.trim()).filter(Boolean);
}

function ledgerValue(snippet, keys) {
  const text = String(snippet || '');
  for (const key of keys) {
    const m = text.match(new RegExp(`"${key}"\\s*:\\s*"([^"]+)"`));
    if (m) return clean(m[1]);
  }
  return '';
}

function stripContext(s) {
  return String(s || '')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/[*`]/g, '');
}

function contextsAround(text, id) {
  const source = String(text || '');
  const out = [];
  let pos = 0;
  while ((pos = source.indexOf(id, pos)) >= 0) {
    out.push({
      before: stripContext(source.slice(Math.max(0, pos - 80), pos)),
      after: stripContext(source.slice(pos + id.length, pos + id.length + 64)),
    });
    pos += id.length;
    if (out.length >= 8) break;
  }
  return out;
}

function geneFromText(id, answer) {
  for (const { before, after } of contextsAround(answer, id)) {
    for (const re of [
      new RegExp(`(${GENE})\\s*[（(]\\s*$`),
      new RegExp(`(${GENE})\\s*[|｜]\\s*$`),
      new RegExp(`(${GENE})\\s+$`),
    ]) {
      const m = before.match(re);
      if (m && !notGene(m[1])) return m[1];
    }
    for (const re of [
      new RegExp(`^\\s*[）)]?\\s*[（(]?\\s*(${GENE})\\b`),
      new RegExp(`^\\s*[|｜]\\s*(${GENE})\\b`),
    ]) {
      const m = after.match(re);
      if (m && !notGene(m[1])) return m[1];
    }
  }
  return '';
}

function geneFromSnippet(id, snippet) {
  const text = String(snippet || '');
  const direct = ledgerValue(text, ['approvedSymbol', 'symbol', 'geneSymbol']);
  if (direct && GENE_RE.test(direct)) return direct;
  const m = text.match(new RegExp(`"(${GENE})"\\s*:\\s*\\[\\s*\\{\\s*"id"\\s*:\\s*"${id}"`));
  if (m) return m[1];
  const cells = ledgerCells(text);
  const at = cells.indexOf(id);
  if (at >= 0) {
    for (const c of [cells[at - 1], cells[at + 1]]) {
      if (c && GENE_RE.test(c)) return c;
    }
  }
  return '';
}

function trimDisease(name) {
  let s = clean(name)
    .replace(/^[-–—·、\s]+/, '')
    .replace(/[）)\]】,，。；;:：.、\s]+$/, '')
    .replace(/^(?:(?:the|a|an|risk of|associated with|known as)\s+)+/i, '')
    .replace(/^(?:(?:与|和|及|以及|或|即|为|是|称为|又名)\s*)+/, '')
    .replace(/^[A-Z][A-Z0-9.-]{1,14}\s*(?:与|和|及|以及|或)?\s+/, '');
  s = clean(s).replace(/[的\s]+$/, '').replace(/等+$/, '').trim();
  return s;
}

/* 疾病名前的窗口里常带着同句的基因标识符，先掐掉最后一个括号组，再剥掉句子谓语 */
function beforeName(before) {
  let s = String(before || '');
  const close = Math.max(s.lastIndexOf(')'), s.lastIndexOf('）'));
  if (close >= 0 && /(?:ENSG\d+|PMID\s*\d+|MONDO_|EFO_)/.test(s.slice(Math.max(0, close - 40), close))) {
    s = s.slice(close + 1);
  }
  s = s.replace(/^[\s\-–—·、|｜：:，,。；;]+/, '').replace(/[\s|｜（(]+$/, '');
  s = s.replace(/^[A-Z][A-Z0-9.-]{1,14}\s*(?:与|和|及|以及|或)?\s+/, '');
  let cut = -1;
  for (const word of ['为', '是', '称为', '即', '指', '包括', '例如', '如']) {
    cut = Math.max(cut, s.lastIndexOf(word));
  }
  if (cut > 4) s = s.slice(cut + 1);
  return trimDisease(s);
}

function usableDiseaseName(name) {
  return Boolean(name) && !LABELS.has(name) && !STOP_PREFIX.test(name) && !STOP_EN.test(name)
    && !(GENE_LIKE_RE.test(name) && !isQualifier(name));
}

function diseaseFromText(id, answer) {
  for (const { before, after } of contextsAround(answer, id)) {
    const candidates = [];
    if (/[（(]\s*$/.test(before)) candidates.push(beforeName(before));
    for (const re of [
      new RegExp(`^\\s*[）)]?\\s*(?:\\(|（)?\\s*(${DISEASE_NAME})`),
      new RegExp(`^\\s*[|｜]\\s*(${DISEASE_NAME})`),
    ]) {
      const m = after.match(re);
      if (m) candidates.push(trimDisease(m[1]));
    }
    if (/[|｜]\s*$/.test(before)) candidates.push(beforeName(before));
    for (const name of candidates) {
      if (usableDiseaseName(name)) return name;
    }
  }
  return '';
}

function diseaseFromSnippet(id, snippet) {
  const direct = trimDisease(ledgerValue(snippet, ['diseaseName', 'name', 'label']));
  if (direct && usableDiseaseName(direct)) return direct;
  const cells = ledgerCells(snippet);
  const at = cells.indexOf(id);
  if (at >= 0) {
    for (const c of [cells[at + 1], cells[at - 1]]) {
      if (!c || c === id || c.length < 3) continue;
      if (/^[\d.,;:%]+$/.test(c) || /^(?:MONDO|EFO|Orphanet|HP)_?\d+$/.test(c)) continue;
      if (usableDiseaseName(c)) return c;
    }
  }
  return '';
}

function pubmedCitation(id, snippet) {
  const cells = ledgerCells(snippet);
  const table = (cells[0] || '').startsWith('PMID ');
  const title = clean(table ? cells.slice(3).join(' ') : '') || ledgerValue(snippet, ['title']);
  const date = table ? cells[1] || '' : ledgerValue(snippet, ['pubdate', 'date']);
  const journal = table ? cells[2] || '' : ledgerValue(snippet, ['fulljournalname', 'source', 'journal']);
  return {
    title: title || 'PubMed 文献',
    sub: [date, journal].filter(Boolean).join(' · '),
    named: Boolean(title),
  };
}

export function describeCitation(id, snippet = '', answer = '') {
  const info = idInfo(id);
  const base = {
    id,
    url: info.url,
    site: info.site,
    siteKey: info.site === 'PubMed' ? 'pubmed' : info.site === 'Ensembl' ? 'ensembl' : info.site === 'Open Targets' ? 'ot' : 'unknown',
    displayUrl: info.url.replace(/^https?:\/\//, '').replace(/\/$/, ''),
    kind: '记录',
    title: '来源不明的记录',
    sub: '',
    named: false,
    qualifier: '',
  };

  if (/^PMID \d+$/.test(id)) {
    return { ...base, kind: '文献', ...pubmedCitation(id, snippet) };
  }

  if (/^ENSG\d+$/.test(id)) {
    const symbol = geneFromText(id, answer) || geneFromSnippet(id, snippet);
    return {
      ...base,
      kind: '基因',
      title: symbol || 'Ensembl 基因页',
      named: Boolean(symbol),
    };
  }

  if (/^(MONDO|EFO|Orphanet|HP)_?\d+$/.test(id)) {
    let name = diseaseFromText(id, answer);
    let qualifier = '';
    if (name && isQualifier(name)) {
      qualifier = name;
      name = '';
    }
    if (!name) {
      name = diseaseFromSnippet(id, snippet);
      if (name && isQualifier(name)) {
        qualifier = qualifier || name;
        name = '';
      }
    }
    if (name) name = titleCase(name);
    return {
      ...base,
      kind: '疾病',
      title: name || 'Open Targets 疾病页',
      sub: name ? '' : qualifier,
      named: Boolean(name),
      qualifier,
    };
  }

  return base;
}

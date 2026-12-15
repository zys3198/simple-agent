/* markdown-lite：够读就行，不做完整解析 */
import { linkifyIds, idInfo } from './ids.js';

const esc = s => s.replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
const escAttr = s => String(s || '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

const ID_SOURCE = 'PMID\\s*\\d{1,9}|ENSG\\d{11}|(?:MONDO|EFO|Orphanet|HP)_?\\d+';
const ID_ALL = new RegExp(ID_SOURCE, 'g');
const SCORE_KEYS = 'score|genetic_association|literature|clinical|affected_pathway|genetic_literature|expression|somatic_mutation|datatypeScores?';
const SCORE = new RegExp(`\\b(?:${SCORE_KEYS})\\s*[=:：]\\s*([\\d.]+)`, 'g');
const SCORE_ANY = new RegExp(`\\b(?:${SCORE_KEYS})\\s*[=:：]`);
const PLACE = /\u0001(\d+)\u0001/g;

function chipHtml(id, options) {
  const index = options.citations.indexOf(id);
  const row = options.describe ? options.describe(id) : null;
  const url = (row && row.url) || idInfo(id).url;
  const title = row ? `${row.title} · ${row.site}` : (url ? id : '未核验的标识符');
  if (index < 0) return `<span class="cite-chip missing" title="未核验的标识符">?</span>`;
  return `<a class="cite-chip" href="${escAttr(url)}" target="_blank" rel="noopener" title="${escAttr(title)}">${index + 1}</a>`;
}

/* 正文里的「名称（ID，score=…）」整组收成角标，编号与答案下方网页清单一一对应。
   括号里没有标识符、只有分数键的整组删掉；剩下的「score=0.87」只留数值。 */
function citeify(text, options) {
  const chips = [];
  const put = id => {
    chips.push(chipHtml(id, options));
    return `\u0001${chips.length - 1}\u0001`;
  };
  let out = text.replace(/[（(]([^（）()]*)[）)]/g, (whole, inner) => {
    const ids = [...new Set(inner.match(ID_ALL) || [])];
    if (ids.length) return ids.map(put).join(' ');
    if (SCORE_ANY.test(inner)) return '';
    return whole;
  });
  out = out.replace(SCORE, '$1').replace(ID_ALL, put);
  out = out
    .replace(/[（(]\s*[）)]/g, '')
    .replace(/[，,、；;]{2,}/g, '，')
    .replace(/([，,；;])\s*([。.])/g, '$2')
    .replace(/\s+(?=\u0001\d+\u0001)/g, '')
    .replace(/([，,\s])(\d+(?:\.\d+)?)(?=\u0001\d+\u0001)/g, '$1$2 ')
    .replace(/\s+([，。；、：:])/g, '$1');
  return { text: out, chips };
}

const SECTION = /^\s*(?:\*\*(结论|证据|缺口|方法)\*\*|#{1,4}\s*(结论|证据|缺口|方法)(?=[\s:：]|$))/;
const EVIDENCE_ROW = /^\s*(?:[-*]\s*)?\[(\d+)\]\s*(.*)$/;

function inline(s, options = {}) {
  let text = esc(s);
  let chips = [];
  if (options.clean && options.citations && options.citations.length) {
    const result = citeify(text, options);
    text = result.text;
    chips = result.chips;
  }
  text = text
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\[(\d+)\]/g, '<sup class="cite-ref"><a href="#cite-$1">$1</a></sup>');
  text = linkifyIds(text);
  return text.replace(PLACE, (_, index) => chips[Number(index)]);
}

export function mdToHtml(src, options = {}) {
  const out = [];
  let list = null;
  let section = '';
  const close = () => { if (list) { out.push(`</${list}>`); list = null; } };
  for (const raw of src.split('\n')) {
    const line = raw.trimEnd();
    if (!line.trim()) { close(); continue; }
    const label = line.match(SECTION);
    if (label) section = label[1] || label[2];
    const clean = section !== '证据' && section !== '方法';
    const opts = { ...options, clean };
    const cite = section === '证据' ? line.match(EVIDENCE_ROW) : null;
    let m;
    if (cite) {
      close();
      out.push(
        `<p class="cite-row" id="cite-${cite[1]}"><a class="cite-index" href="#cite-${cite[1]}">[${cite[1]}]</a> ${inline(cite[2], opts)}</p>`,
      );
    } else if ((m = line.match(/^(#{1,4})\s+(.*)$/))) {
      close();
      const lv = Math.min(m[1].length + 2, 5);
      out.push(`<h${lv}>${inline(m[2], opts)}</h${lv}>`);
    } else if ((m = line.match(/^\s*[-*]\s+(.*)$/))) {
      if (list !== 'ul') { close(); out.push('<ul>'); list = 'ul'; }
      out.push(`<li>${inline(m[1], opts)}</li>`);
    } else if ((m = line.match(/^\s*\d+[.)]\s+(.*)$/))) {
      if (list !== 'ol') { close(); out.push('<ol>'); list = 'ol'; }
      out.push(`<li>${inline(m[1], opts)}</li>`);
    } else {
      close();
      out.push(`<p>${inline(line, opts)}</p>`);
    }
  }
  close();
  return out.join('');
}

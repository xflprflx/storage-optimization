/* Copiar JSON da tela: botão ao lado do título (.page-header h1) que copia para a área de transferência os dados da
   tela em JSON, prontos para colar numa IA: os campos do cadastro (rótulo → valor, como estão no formulário, inclusive
   o que ainda não foi salvo) e as tabelas (cabeçalho → célula). Senhas, campos ocultos e arquivos ficam de fora; os
   filtros (formulários GET) entram à parte. Telas sem formulário nem tabela não ganham o botão.
   <div class="nk-nojson"> (ou dentro dele) fica fora do JSON. */
(() => {
  const SKIP_TYPES = ['password', 'hidden', 'file', 'submit', 'button', 'reset', 'image'];
  const clean = s => String(s || '').replace(/\s+/g, ' ').replace(/\s*\*\s*$/, '').trim();
  const visible = el => !!(el.offsetParent || el.getClientRects().length);

  function headOf(el) {
    // campo numa linha de tabela (editor de linhas): o rótulo é o cabeçalho da coluna
    const td = el.closest('td'), t = td && td.closest('table');
    if (!t || !t.tHead || !t.tHead.rows.length) return '';
    let idx = 0;
    for (const c of td.parentElement.cells) { if (c === td) break; idx += c.colSpan || 1; }
    let pos = 0;
    for (const th of t.tHead.rows[t.tHead.rows.length - 1].cells) {
      if (pos === idx) return clean(th.textContent);
      pos += th.colSpan || 1;
    }
    return '';
  }

  function labelOf(el) {
    let txt = headOf(el);
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l) txt = l.innerText;
    }
    if (!txt) { const l = el.closest('label'); if (l) txt = l.innerText; }
    if (!txt) {  // rótulo logo antes, no mesmo bloco (form-label sem "for")
      const box = el.closest('.col, [class*="col-"], .mb-2, .mb-3, .form-group, td, div');
      const l = box && box.querySelector('label, .form-label');
      if (l && !l.contains(el)) txt = l.innerText;
    }
    txt = clean(txt || el.getAttribute('aria-label') || el.title || el.placeholder || el.name);
    return txt.length > 80 ? txt.slice(0, 77) + '…' : txt;
  }

  function valueOf(el) {
    if (el.tagName === 'SELECT') {
      const opts = [...el.selectedOptions].map(o => clean(o.text));
      return el.multiple ? opts : (opts[0] ?? '');
    }
    if (el.type === 'checkbox') return el.checked;
    return el.value;
  }

  const HEAD = 'h2, h3, h4, h5, h6, .card-header, legend, .form-label, label, strong, .fw-semibold';
  function titleOf(el) {
    // o título mais próximo ANTES do bloco (subindo até o formulário): o da seção onde a tabela/lista está
    for (let n = el; n && n.tagName !== 'FORM' && n.tagName !== 'MAIN'; n = n.parentElement) {
      for (let s = n.previousElementSibling, k = 0; s && k < 4; s = s.previousElementSibling, k++) {
        const h = s.matches(HEAD) ? s : s.querySelector(HEAD);
        if (h && clean(h.textContent)) return clean(h.textContent);
      }
    }
    return _t('linhas');
  }
  const ROW = 'tbody tr, .bin-row';
  const isRowField = el => {
    const row = el.closest(ROW);
    if (!row) return false;
    if (row.matches('.bin-row')) return true;
    // linha de tabela com campos de verdade (não só o checkbox de seleção da lista)
    return !!headOf(el) && !!row.querySelector('input:not([type=checkbox]):not([type=hidden]), select, textarea');
  };

  function fields(form) {
    const out = {};
    const rowsOf = new Map();  // <tr> de editor de linhas → objeto da linha
    const put = (k, v) => {
      if (!(k in out)) { out[k] = v; return; }
      if (Array.isArray(out[k]) && out[k].__multi) { out[k].push(v); return; }
      const arr = [out[k], v]; arr.__multi = true; out[k] = arr;  // mesmo rótulo repetido (linhas de um editor): lista
    };
    const groups = {};  // checkboxes com o mesmo nome = lista do que está marcado
    for (const el of form.querySelectorAll('input, select, textarea')) {
      if (!el.name || el.disabled || SKIP_TYPES.includes(el.type) || el.closest('.nk-nojson, template')) continue;
      if (!visible(el) && el.type !== 'checkbox' && el.type !== 'radio') continue;
      if (el.type === 'radio') {
        if (el.checked) {
          const grp = el.closest('fieldset');
          const leg = grp && grp.querySelector('legend');
          put(clean(leg ? leg.innerText : el.name), labelOf(el));
        }
        continue;
      }
      if (el.type === 'checkbox') {
        const same = form.querySelectorAll(`input[type=checkbox][name="${CSS.escape(el.name)}"]`);
        if (same.length > 1) {
          if (!groups[el.name]) {
            groups[el.name] = true;
            const grp = el.closest('fieldset');
            const leg = grp && grp.querySelector('legend');
            put(clean(leg ? leg.innerText : el.name), [...same].filter(c => c.checked).map(labelOf));
          }
          continue;
        }
      }
      if (el.closest('tbody tr') && !isRowField(el)) continue;  // checkbox de seleção das linhas de uma lista
      const tr = isRowField(el) ? el.closest(ROW) : null;
      if (tr) {  // linha de editor: um objeto por linha, numa lista com o título da seção
        if (!rowsOf.has(tr)) {
          const row = {};
          rowsOf.set(tr, row);
          const key = titleOf(tr.closest('table') || tr.parentElement);
          (out[key] = Array.isArray(out[key]) ? out[key] : []).push(row);
        }
        const row = rowsOf.get(tr), k = labelOf(el);
        row[k in row ? `${k} (2)` : k] = valueOf(el);
        continue;
      }
      put(labelOf(el), valueOf(el));
    }
    return out;
  }

  function tables(root) {
    const out = [];
    for (const t of root.querySelectorAll('table')) {
      if (t.closest('.nk-nojson, .dropdown-menu, .popover, .tooltip') || (t.parentElement && t.parentElement.closest('table'))) continue;
      if (!visible(t) || typeof nkTableRows !== 'function') continue;
      if (t.querySelector('tbody input[name]:not([type=checkbox]):not([type=hidden]), tbody select[name], tbody textarea[name]')) continue;  // editor: já vai em "cadastro"
      const { rows, head } = nkTableRows(t);
      if (rows.length - head < 1) continue;
      const heads = t.tHead && t.tHead.rows.length ? [...t.tHead.rows[t.tHead.rows.length - 1].cells].flatMap(c => [c.textContent, ...Array(Math.max(0, (c.colSpan || 1) - 1)).fill('')]) : null;
      const keys = (heads || (head ? rows[head - 1] : rows[0].map((_c, i) => _t('coluna {n}', { n: i + 1 }))))
        .map((k, i) => clean(k) || _t('coluna {n}', { n: i + 1 }));
      const lines = rows.slice(head).map(r => {
        const o = {};
        r.forEach((v, i) => { if (keys[i] && v !== '') o[keys[i]] = v; });
        return o;
      }).filter(o => Object.keys(o).length);
      if (!lines.length) continue;
      out.push({ titulo: titleOf(t), linhas: lines });
    }
    return out;
  }

  function collect() {
    const main = document.querySelector('main') || document.body;
    const data = { tela: clean((document.querySelector('.page-header h1') || {}).innerText || document.title), url: location.pathname + location.search };
    const forms = [...main.querySelectorAll('form')].filter(f => !f.closest('.nk-nojson'));
    const reg = {}, filt = {};
    for (const f of forms) {
      const action = (f.getAttribute('action') || '').toLowerCase();
      if (/\/(delete|logout)\b|bulk-delete|\/preview$/.test(action)) continue;
      const vals = fields(f);
      Object.assign((f.method || 'get').toLowerCase() === 'post' ? reg : filt, vals);
    }
    if (Object.keys(reg).length) data.cadastro = reg;
    if (Object.keys(filt).length) data.filtros = filt;
    const tb = tables(main);
    if (tb.length) data.tabelas = tb;
    return data;
  }

  async function copy(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (_e) { /* sem HTTPS: plano B */ }
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (_e) { ok = false; }
    ta.remove();
    return ok;
  }

  function setup() {
    const h1 = document.querySelector('.page-header h1');
    const main = document.querySelector('main');
    if (!h1 || !main || h1.dataset.nkJson) return;
    if (!main.querySelector('form input[name], form select[name], form textarea[name], table')) return;
    h1.dataset.nkJson = '1';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.id = 'nkCopyJson';
    btn.className = 'btn btn-sm btn-outline-secondary nk-copy-json';
    btn.title = _t('Copiar os dados desta tela em JSON (para colar numa IA)');
    btn.innerHTML = `<i class="bi bi-braces"></i> <span>${_t('Copiar JSON')}</span>`;
    btn.addEventListener('click', async () => {
      const text = JSON.stringify(collect(), null, 2);
      const ok = await copy(text);
      const span = btn.querySelector('span'), old = span.textContent;
      span.textContent = ok ? _t('Copiado!') : _t('Não foi possível copiar');
      btn.classList.toggle('btn-outline-success', ok);
      setTimeout(() => { span.textContent = old; btn.classList.remove('btn-outline-success'); }, 2000);
    });
    const wrap = document.createElement('div');
    wrap.className = 'd-flex align-items-center gap-2 flex-wrap';
    h1.parentNode.insertBefore(wrap, h1);
    wrap.appendChild(h1);
    wrap.appendChild(btn);
  }

  window.nkCollectJson = collect;
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => setTimeout(setup, 0));
  else setup();
})();

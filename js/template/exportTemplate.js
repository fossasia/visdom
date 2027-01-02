/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

function buildExportHtml(title, paneData, validIds) {
  const safeData = JSON.stringify(paneData).replace(
    /<\/script/gi,
    '<\\/script'
  );
  const safeIds = JSON.stringify(validIds).replace(/<\/script/gi, '<\\/script');
  const S = '<' + '/script>';
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>${title}</title>
<script src="https://cdn.plot.ly/plotly-3.7.0.min.js">${S}
<style>
*{box-sizing:border-box}
body{margin:0;padding:14px;font-family:Arial,sans-serif;background:#f0f2f5}
h1{text-align:center;color:#337ab7;font-size:1.2rem;margin:0 0 16px}
#board{display:flex;flex-wrap:wrap;gap:14px;align-items:flex-start}
.pw{background:#fff;border:1px solid #d1d5db;border-radius:5px;
    box-shadow:0 1px 5px rgba(0,0,0,.09);display:flex;flex-direction:column;
    resize:both;overflow:hidden;min-width:180px;min-height:120px}
.ph{background:#337ab7;color:#fff;padding:6px 10px;font-size:12px;
    font-weight:bold;flex-shrink:0;white-space:nowrap;overflow:hidden;
    text-overflow:ellipsis}
.pc{flex:1;overflow:auto;min-height:0;position:relative}
.pc img,.pc video{max-width:100%;height:auto;display:block;margin:auto}
.pc audio{width:100%;display:block}
.pad{padding:8px}
.pc table{width:100%;border-collapse:collapse;font-size:12px}
.pc td,.pc th{border:1px solid #e5e7eb;padding:4px 8px}
.pc th{background:#f5f7fa;font-weight:600}
.note{padding:10px;font-size:11px;color:#999;font-style:italic}
</style>
</head>
<body>
<h1>${title}</h1>
<div id="board"></div>
<script>
const DATA = ${safeData};
const IDS  = ${safeIds};

const plotEls = {};

function mkEl(tag, cls) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  return e;
}

const BLOCKED_TAGS = new Set([
  'script',
  'iframe',
  'frame',
  'frameset',
  'object',
  'embed',
  'applet',
  'base',
  'link',
  'meta',
  'template',
  'foreignobject',
  'animate',
  'animatemotion',
  'animatetransform',
  'set',
  'handler',
]);
const URL_ATTRS = new Set([
  'href',
  'xlink:href',
  'src',
  'action',
  'formaction',
  'data',
  'poster',
  'background',
]);
const SRCSET_ATTRS = new Set(['srcset', 'imagesrcset']);
const HTTP_MEDIA_TAGS = new Set(['img', 'audio', 'video', 'source']);
const RESOURCE_URL_ATTRS = new Set(['src', 'poster', 'data', 'background']);
const SAFE_DATA_RASTER_RE = /^data:image\\/(png|jpe?g|gif|webp|bmp);/i;
const SAFE_DATA_SVG_RE = /^data:image\\/svg\\+xml;/i;
const SAFE_DATA_AUDIO_RE = /^data:audio\\/(mpeg|mp3|wav|ogg|webm|mp4|aac);/i;
const SAFE_DATA_VIDEO_RE = /^data:video\\/(mp4|webm|ogg);/i;
const SAFE_LINK_SCHEME_RE = /^(https?:|mailto:|tel:)/i;
const SAFE_HTTP_RE = /^https?:/i;

function normalizeUrl(value) {
  return String(value).replace(/[\\u0000-\\u0020\\u007f]+/g, '');
}

function isUnsafeUrl(tag, attrName, value) {
  const normalized = normalizeUrl(value);
  if (!normalized || normalized.startsWith('#')) {
    return false;
  }
  const lower = normalized.toLowerCase();
  if (lower.startsWith('javascript:') || lower.startsWith('vbscript:')) {
    return true;
  }
  const isSvgDataAllowed =
    ((attrName === 'src' || attrName === 'srcset' ||
      attrName === 'imagesrcset') &&
      (tag === 'img' || tag === 'source')) ||
    ((attrName === 'href' || attrName === 'xlink:href') && tag === 'image');
  const isMediaSrc =
    attrName === 'src' &&
    (tag === 'audio' || tag === 'video' || tag === 'source');
  const isResourceAttr =
    RESOURCE_URL_ATTRS.has(attrName) ||
    SRCSET_ATTRS.has(attrName) ||
    (tag !== 'a' && (attrName === 'href' || attrName === 'xlink:href'));

  if (lower.startsWith('data:')) {
    if (SAFE_DATA_RASTER_RE.test(normalized)) return false;
    if (isSvgDataAllowed && SAFE_DATA_SVG_RE.test(normalized)) return false;
    if (isMediaSrc && SAFE_DATA_AUDIO_RE.test(normalized)) return false;
    if (isMediaSrc && SAFE_DATA_VIDEO_RE.test(normalized)) return false;
    return true;
  }
  if (isResourceAttr) {
    if (
      HTTP_MEDIA_TAGS.has(tag) &&
      (attrName === 'src' ||
        attrName === 'poster' ||
        SRCSET_ATTRS.has(attrName)) &&
      SAFE_HTTP_RE.test(normalized)
    ) {
      return false;
    }
    return true;
  }
  return !SAFE_LINK_SCHEME_RE.test(normalized);
}

function sanitizeSrcset(tag, attrName, rawValue) {
  const str = String(rawValue);
  const kept = [];
  let i = 0;
  while (i < str.length) {
    while (i < str.length && /[\\s,]/.test(str[i])) i += 1;
    if (i >= str.length) break;
    const urlStart = i;
    while (i < str.length && !/\\s/.test(str[i])) {
      if (str[i] === ',' && !/^data:/i.test(str.slice(urlStart, i))) {
        break;
      }
      i += 1;
    }
    const url = str.slice(urlStart, i);
    const descStart = i;
    while (i < str.length && str[i] !== ',') i += 1;
    const desc = str.slice(descStart, i).trim();
    if (i < str.length && str[i] === ',') i += 1;
    if (!isUnsafeUrl(tag, attrName, url)) {
      kept.push(desc ? url + ' ' + desc : url);
    }
  }
  return kept.join(', ');
}

function decodeCssEscapes(input) {
  return String(input)
    .replace(/\\r\\n|[\\r\\f]/g, '\\n')
    .replace(
      /\\\\([0-9a-fA-F]{1,6})[ \\t\\n]?|\\\\(.)/g,
      (_, hex, ch) => {
        if (hex) {
          const code = parseInt(hex, 16);
          if (code === 0 || code > 0x10ffff) return '\\uFFFD';
          return String.fromCodePoint(code);
        }
        return ch;
      }
    );
}

function asciiLowerChar(ch) {
  const code = ch.charCodeAt(0);
  return code >= 65 && code <= 90 ? String.fromCharCode(code + 32) : ch;
}

function toAsciiLower(str) {
  // Preserves exact code-unit length/offsets (unlike String.toLowerCase).
  return String(str).replace(/[A-Z]/g, asciiLowerChar);
}

function readCssIdent(css, start) {
  let i = start;
  while (i < css.length) {
    const ch = css[i];
    if (ch === '\\\\' && i + 1 < css.length) {
      i += 2;
      if (/[0-9a-fA-F]/.test(css[i - 1])) {
        let count = 1;
        while (count < 6 && i < css.length && /[0-9a-fA-F]/.test(css[i])) {
          i += 1;
          count += 1;
        }
        if (i < css.length && /[ \\t\\n]/.test(css[i])) {
          i += 1;
        }
      }
      continue;
    }
    if (/[a-zA-Z0-9_-]/.test(ch)) {
      i += 1;
      continue;
    }
    break;
  }
  return i;
}

function readCssString(css, start) {
  const quote = css[start];
  let i = start + 1;
  while (i < css.length) {
    const ch = css[i];
    if (ch === '\\\\') {
      i = Math.min(i + 2, css.length);
      continue;
    }
    if (ch === quote) {
      return i + 1;
    }
    if (ch === '\\n' || ch === '\\r' || ch === '\\f') {
      return i;
    }
    i += 1;
  }
  return css.length;
}

function stripCssComments(cssText) {
  const css = String(cssText);
  let out = '';
  let i = 0;
  while (i < css.length) {
    const ch = css[i];
    if (ch === '"' || ch === "'") {
      const end = readCssString(css, i);
      out += css.slice(i, end);
      i = end;
      continue;
    }
    if (ch === '/' && css[i + 1] === '*') {
      const close = css.indexOf('*/', i + 2);
      if (close === -1) {
        break;
      }
      i = close + 2;
      continue;
    }
    out += ch;
    i += 1;
  }
  return out;
}

function neutralizeCssUrls(css) {
  let out = '';
  let i = 0;
  while (i < css.length) {
    const ch = css[i];
    if (ch === '"' || ch === "'") {
      const end = readCssString(css, i);
      out += css.slice(i, end);
      i = end;
      continue;
    }
    if (ch === '@') {
      const nameEnd = readCssIdent(css, i + 1);
      const name = toAsciiLower(decodeCssEscapes(css.slice(i + 1, nameEnd)));
      if (name === 'import' || name === 'charset') {
        let k = nameEnd;
        while (k < css.length && css[k] !== ';') {
          if (css[k] === '"' || css[k] === "'") {
            k = readCssString(css, k);
            continue;
          }
          k += 1;
        }
        i = k >= css.length ? css.length : k + 1;
        continue;
      }
      out += css.slice(i, nameEnd);
      i = nameEnd;
      continue;
    }
    if (/[a-zA-Z_-]/.test(ch) || ch === '\\\\') {
      const prev = i > 0 ? css[i - 1] : '';
      const endIdent = readCssIdent(css, i);
      const rawIdent = css.slice(i, endIdent);
      const isIdentStart = !/[a-zA-Z0-9_.-]/.test(prev);
      if (isIdentStart && rawIdent) {
        const decoded = toAsciiLower(decodeCssEscapes(rawIdent));
        let j = endIdent;
        while (j < css.length && /\\s/.test(css[j])) j += 1;
        const nextCh = j < css.length ? css[j] : '';
        if (decoded === 'url' && nextCh === '(') {
          let close = j + 1;
          while (close < css.length && css[close] !== ')') {
            if (css[close] === '"' || css[close] === "'") {
              close = readCssString(css, close);
              continue;
            }
            close += 1;
          }
          if (close >= css.length) {
            out += 'none';
            break;
          }
          let inner = css.slice(j + 1, close).trim();
          if (
            (inner.startsWith('"') && inner.endsWith('"')) ||
            (inner.startsWith("'") && inner.endsWith("'"))
          ) {
            inner = inner.slice(1, -1);
          }
          const decodedUrl = normalizeUrl(decodeCssEscapes(inner));
          out += decodedUrl.startsWith('#')
            ? 'url(' + inner + ')'
            : 'none';
          i = close + 1;
          continue;
        }
        if (
          (decoded === 'image-set' || decoded === '-webkit-image-set') &&
          nextCh === '('
        ) {
          let depth = 1;
          let close = j + 1;
          while (close < css.length && depth > 0) {
            const c2 = css[close];
            if (c2 === '"' || c2 === "'") {
              close = readCssString(css, close);
              continue;
            }
            if (c2 === '(') depth += 1;
            else if (c2 === ')') depth -= 1;
            close += 1;
          }
          out += 'none';
          i = close;
          continue;
        }
        if (
          (decoded === 'expression' && nextCh === '(') ||
          ((decoded === 'behavior' || decoded === '-moz-binding') &&
            nextCh === ':')
        ) {
          out += ' ';
          i = j + 1;
          continue;
        }
      }
      if (endIdent === i) {
        out += ch;
        i += 1;
        continue;
      }
      out += rawIdent;
      i = endIdent;
      continue;
    }
    out += ch;
    i += 1;
  }
  return out;
}

const CSS_VALUE_ATTRS = new Set([
  'style',
  'filter',
  'cursor',
  'fill',
  'stroke',
  'mask',
  'clip-path',
  'marker',
  'marker-start',
  'marker-mid',
  'marker-end',
  'color-profile',
]);

function sanitizeStyleText(cssText) {
  // Normalize CRLF/CR/FF per CSS Syntax before comment & token scanning.
  const norm = String(cssText).replace(/\\r\\n|[\\r\\f]/g, '\\n');
  return neutralizeCssUrls(stripCssComments(norm));
}

function sanitizeHtmlFragment(raw) {
  const doc = new DOMParser().parseFromString(String(raw), 'text/html');
  // Form named controls shadow Element members, so read them from prototypes.
  const getTagName = Object.getOwnPropertyDescriptor(
    Element.prototype,
    'tagName'
  ).get;
  const getAttributes = Object.getOwnPropertyDescriptor(
    Element.prototype,
    'attributes'
  ).get;
  const removeAttr = Element.prototype.removeAttribute;
  const setAttr = Element.prototype.setAttribute;
  const removeNode = Element.prototype.remove;

  const frag = document.createDocumentFragment();
  // HTML document parsing places leading <style> elements in doc.head.
  Array.from(doc.head.querySelectorAll('style')).forEach((el) => {
    el.textContent = sanitizeStyleText(el.textContent || '');
    Array.from(getAttributes.call(el)).forEach((attr) => {
      if (attr.name.toLowerCase().startsWith('on')) {
        removeAttr.call(el, attr.name);
      }
    });
    frag.appendChild(document.adoptNode(el));
  });

  const elements = Array.from(doc.body.querySelectorAll('*'));
  elements.forEach((el) => {
    const tag = getTagName.call(el).toLowerCase();
    if (BLOCKED_TAGS.has(tag)) {
      removeNode.call(el);
      return;
    }
    if (tag === 'style') {
      el.textContent = sanitizeStyleText(el.textContent || '');
    }
    Array.from(getAttributes.call(el)).forEach((attr) => {
      const name = attr.name.toLowerCase();
      if (CSS_VALUE_ATTRS.has(name)) {
        const cleaned = sanitizeStyleText(attr.value);
        if (cleaned.trim()) {
          setAttr.call(el, attr.name, cleaned);
        } else {
          removeAttr.call(el, attr.name);
        }
        return;
      }
      if (SRCSET_ATTRS.has(name)) {
        const cleaned = sanitizeSrcset(tag, name, attr.value);
        if (cleaned) {
          setAttr.call(el, attr.name, cleaned);
        } else {
          removeAttr.call(el, attr.name);
        }
        return;
      }
      if (
        name.startsWith('on') ||
        name === 'srcdoc' ||
        name === 'ping' ||
        (URL_ATTRS.has(name) && isUnsafeUrl(tag, name, attr.value))
      ) {
        removeAttr.call(el, attr.name);
      }
    });
  });
  while (doc.body.firstChild) {
    frag.appendChild(document.adoptNode(doc.body.firstChild));
  }
  return frag;
}

function renderContent(id, pane, pc) {
  const c = pane.content;
  const t = pane.type;

  // Any Plotly-compatible pane (plot, surface, or unknown with .data)
  if ((t === 'plot' || t === 'surface') && c && c.data) {
    const layout = Object.assign({}, c.layout || {});
    layout.autosize = true;
    if (!layout.margin) layout.margin = {};
    layout.margin.b = Math.max(layout.margin.b || 0, 50);
    const w = mkEl('div');
    w.style.cssText = 'width:100%;height:100%;min-height:160px';
    pc.appendChild(w);
    Plotly.newPlot(
      w,
      c.data,
      layout,
      {
        responsive: true,
        scrollZoom: true,
        modeBarButtonsToRemove: ['sendDataToCloud'],
      }
    );
    plotEls[id] = w;
    return;
  }

  // Image
  if (t === 'image') {
    const src = c && (c.src || (typeof c === 'string' ? c : null));
    if (!src) {
      pc.innerHTML = '<p class="note">Image unavailable</p>';
      return;
    }
    const d = mkEl('div', 'pad');
    const img = mkEl('img'); img.src = src;
    d.appendChild(img); pc.appendChild(d);
    return;
  }

  // Image history
  if (t === 'image_history') {
    let src = c && c.src;
    if (!src && Array.isArray(c) && c.length) {
      // Match ImagePane: a missing or malformed selection (including a
      // blank string, which Number() would coerce to 0) shows the last
      // frame, matching the server's selection after an append.
      const raw = pane.selected;
      const parsed = (typeof raw === 'number' ||
        (typeof raw === 'string' && raw.trim() !== ''))
        ? Number(raw) : NaN;
      const idx = Number.isFinite(parsed) ? Math.trunc(parsed) : c.length - 1;
      const item = c[Math.min(c.length - 1, Math.max(0, idx))];
      src = item && (item.src || (typeof item === 'string' ? item : null));
    }
    if (!src) {
      pc.innerHTML = '<p class="note">Image unavailable</p>';
      return;
    }
    const d = mkEl('div', 'pad');
    const img = mkEl('img'); img.src = String(src);
    d.appendChild(img); pc.appendChild(d);
    return;
  }

  // Text
  if (t === 'text') {
    const d = mkEl('div', 'pad');
    d.style.fontSize = '13px';
    d.appendChild(sanitizeHtmlFragment(c ? String(c) : ''));
    pc.appendChild(d);
    return;
  }

  // SVG
  if (t === 'svg') {
    const raw = c ? (c.content || (typeof c === 'string' ? c : '')) : '';
    const d = mkEl('div', 'pad');
    d.style.textAlign = 'center';
    const frag = sanitizeHtmlFragment(raw);
    const s = frag.querySelector('svg');
    if (s) { s.style.maxWidth = '100%'; s.style.height = 'auto'; }
    d.appendChild(frag);
    pc.appendChild(d);
    return;
  }

  // Audio
  if (t === 'audio') {
    const src = c
      && (c.src || c.contentUrl || (typeof c === 'string' ? c : null));
    if (!src) {
      pc.innerHTML = '<p class="note">Audio unavailable</p>';
      return;
    }
    const d = mkEl('div', 'pad');
    const a = mkEl('audio'); a.controls = true; a.src = String(src);
    d.appendChild(a); pc.appendChild(d);
    return;
  }

  // Video
  if (t === 'video') {
    const src = c
      && (c.src || c.contentUrl || (typeof c === 'string' ? c : null));
    if (!src) {
      pc.innerHTML = '<p class="note">Video unavailable</p>';
      return;
    }
    const d = mkEl('div', 'pad');
    const v = mkEl('video');
    v.controls = true;
    v.src = String(src);
    v.style.maxWidth = '100%';
    d.appendChild(v); pc.appendChild(d);
    return;
  }

  // Properties
  if (t === 'properties') {
    const props = Array.isArray(c) ? c : (c && c.properties) || [];
    const tbl = mkEl('table');
    tbl.innerHTML = '<thead><tr><th>Property</th><th>Value</th></tr></thead>';
    const tb = tbl.createTBody();
    props.forEach((p) => {
      if (!p) return;
      const r = tb.insertRow();
      r.insertCell().textContent = p.name || '';
      r.insertCell().textContent = p.value !== undefined ? String(p.value) : '';
    });
    pc.appendChild(tbl);
    return;
  }

  // Table
  if (t === 'table') {
    const headers = (c && Array.isArray(c.headers)) ? c.headers : [];
    const rows = (c && Array.isArray(c.rows)) ? c.rows : [];
    if (!headers.length) {
      pc.innerHTML = '<p class="note">Table: no data</p>';
      return;
    }
    const tbl = mkEl('table');
    const headRow = tbl.createTHead().insertRow();
    headers.forEach((h) => {
      const th = document.createElement('th');
      th.textContent = h !== undefined && h !== null ? String(h) : '';
      headRow.appendChild(th);
    });
    const tb = tbl.createTBody();
    rows.forEach((row) => {
      if (!Array.isArray(row)) return;
      const r = tb.insertRow();
      headers.forEach((_, i) => {
        const cell = row[i];
        r.insertCell().textContent =
          cell !== undefined && cell !== null ? String(cell) : '';
      });
    });
    pc.appendChild(tbl);
    return;
  }

  // Network -> Plotly scatter
  // Circular initial layout; edges as one line trace with null separators.
  if (t === 'network') {
    const nodes = (c && c.nodes) || [];
    const edges = (c && c.edges) || [];
    if (!nodes.length) {
      pc.innerHTML = '<p class="note">Network: no node data</p>';
      return;
    }

    const step = (2 * Math.PI) / nodes.length;
    const pos  = {};
    nodes.forEach((n, i) => {
      const nid = n.id !== undefined ? n.id : i;
      pos[nid] = {
        x: Math.cos(i * step - Math.PI / 2),
        y: Math.sin(i * step - Math.PI / 2),
      };
    });

    const ex = [], ey = [];
    edges.forEach((e) => {
      const from = e.from ?? (e.source && (e.source.id ?? e.source));
      const to   = e.to   ?? (e.target && (e.target.id ?? e.target));
      const f = pos[from];
      const t2 = pos[to];
      if (f && t2) { ex.push(f.x, t2.x, null); ey.push(f.y, t2.y, null); }
    });

    const traces = [];
    if (ex.length) {
      traces.push({
        type: 'scatter', mode: 'lines', x: ex, y: ey,
        line: { color: '#bbb', width: 1 },
        hoverinfo: 'none', showlegend: false,
      });
    }
    traces.push({
      type: 'scatter', mode: 'markers+text',
      x: nodes.map((n, i) => pos[n.id !== undefined ? n.id : i].x),
      y: nodes.map((n, i) => pos[n.id !== undefined ? n.id : i].y),
      text: nodes.map((n) => String(
        n.label !== undefined ? n.label
          : (n.id !== undefined ? n.id : ''),
      )),
      textposition: 'top center',
      marker:       { size: 10, color: '#337ab7', opacity: 0.85 },
      showlegend:   false,
    });

    const w = mkEl('div');
    w.style.cssText = 'width:100%;height:100%;min-height:160px';
    pc.appendChild(w);
    Plotly.newPlot(w, traces, {
      autosize: true,
      margin:   { t: 10, b: 10, l: 10, r: 10 },
      xaxis:    { showgrid: false, zeroline: false, showticklabels: false },
      yaxis:    { showgrid: false, zeroline: false, showticklabels: false },
    }, { responsive: true, modeBarButtonsToRemove: ['sendDataToCloud'] });
    plotEls[id] = w;
    return;
  }

  // Embeddings
  if (t === 'embeddings') {
    let xs, ys, labels = (c && c.labels) || [];

    const pts = c && (c.points || c.embeddings);
    if (Array.isArray(pts) && pts.length) {
      xs = pts.map((p) => p[0]);
      ys = pts.map((p) => p[1]);
    }
    else if (c && Array.isArray(c.x) && Array.isArray(c.y)) {
      xs = c.x; ys = c.y;
    }

    else if (c && Array.isArray(c.X) && c.X.length) {
      xs = c.X.map((p) => p[0]);
      ys = c.X.map((p) => p[1]);
      if (!labels.length && c.Y) labels = c.Y;
    }

    if (xs && xs.length) {
      const w = mkEl('div');
      w.style.cssText = 'width:100%;height:100%;min-height:160px';
      pc.appendChild(w);
      Plotly.newPlot(w, [{
        type: 'scatter', mode: labels.length ? 'markers+text' : 'markers',
        x: xs, y: ys,
        text:         labels,
        textposition: 'top center',
        textfont:     { size: 9 },
        marker:       { size: 5, opacity: 0.7 },
      }], {
        autosize: true,
        margin: { t: 20, b: 30, l: 30, r: 10 },
      }, { responsive: true, modeBarButtonsToRemove: ['sendDataToCloud'] });
      plotEls[id] = w;
      return;
    }
    pc.innerHTML = '<p class="note">Embeddings: unsupported data format</p>';
    return;
  }

  const note = mkEl('p', 'note');
  note.textContent = 'Type "' + t + '" not supported for export';
  pc.appendChild(note);
}

function renderPane(id) {
  const pane  = DATA[id];
  const board = document.getElementById('board');

  const pw = mkEl('div', 'pw');
  pw.style.width  = pane.initW + 'px';
  pw.style.height = pane.initH + 'px';

  const ph = mkEl('div', 'ph'); ph.textContent = pane.title;
  const pc = mkEl('div', 'pc');

  pw.appendChild(ph);
  pw.appendChild(pc);
  board.appendChild(pw);

  renderContent(id, pane, pc);
  if (window.ResizeObserver && plotEls[id]) {
    new ResizeObserver(() => {
      try { Plotly.Plots.resize(plotEls[id]); } catch (_) {}
    }).observe(pw);
  }
}

IDS.forEach(renderPane);
${S}
</body>
</html>`;
}

export default buildExportHtml;

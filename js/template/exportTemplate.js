/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

// Exported standalone files are opened outside Visdom's origin, so pane HTML
// cannot be trusted. Keep formatting and inline SVG, drop anything that can
// run script. Inlined into the exported page with toString() so the file stays
// self-contained; keep the function free of outer references.
function sanitizeHtml(html) {
  const source = html === null || html === undefined ? '' : String(html);
  if (!source) return '';

  const tags = [
    'a', 'abbr', 'b', 'blockquote', 'br', 'caption', 'code', 'col', 'colgroup',
    'dd', 'del', 'details', 'div', 'dl', 'dt', 'em', 'figcaption', 'figure',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'i', 'img', 'ins', 'kbd', 'li',
    'mark', 'ol', 'p', 'pre', 'q', 's', 'samp', 'small', 'span', 'strong',
    'sub', 'summary', 'sup', 'table', 'tbody', 'td', 'tfoot', 'th', 'thead',
    'time', 'tr', 'u', 'ul', 'var', 'style',
    // Media panes and media embedded in a text pane keep playing.
    'audio', 'video', 'source', 'track', 'picture',
    'svg', 'g', 'path', 'rect', 'circle', 'ellipse', 'line', 'polyline',
    'polygon', 'text', 'tspan', 'defs', 'lineargradient', 'radialgradient',
    'stop', 'clippath', 'mask', 'symbol', 'marker', 'pattern', 'image', 'title',
    'desc', 'use', 'filter', 'fegaussianblur', 'feoffset', 'femerge',
    'femergenode', 'fecolormatrix', 'feblend', 'foreignobject', 'textpath',
    'feflood', 'fecomposite', 'fedropshadow', 'feconvolvematrix',
    'fedisplacementmap', 'feturbulence', 'fediffuselighting',
    'fespecularlighting', 'femorphology', 'fetile', 'fecomponenttransfer',
    'fefuncr', 'fefuncg', 'fefuncb', 'fefunca', 'fedistantlight',
    'fepointlight', 'fespotlight'
  ];
  // foreignObject is parsed but dropped again below: it carries HTML inside
  // SVG and is a known sanitizer bypass, so it is only listed to keep the
  // walk from treating it as an unknown element.
  const dropped = { foreignobject: true };
  const attrs = [
    'class', 'style', 'title', 'id', 'width', 'height', 'alt', 'src', 'href',
    'xlink:href', 'colspan', 'rowspan', 'align', 'dir', 'lang', 'target',
    'rel', 'viewbox', 'xmlns', 'xmlns:xlink', 'version', 'role',
    // Media elements.
    'controls', 'autoplay', 'loop', 'muted', 'preload', 'poster',
    'playsinline', 'type', 'kind', 'srclang', 'label', 'default', 'media',
    // SVG geometry and structure.
    'd', 'fill', 'stroke', 'stroke-width', 'stroke-linecap',
    'stroke-linejoin', 'stroke-dasharray', 'stroke-dashoffset',
    'stroke-miterlimit', 'stroke-opacity', 'transform', 'transform-origin',
    'cx', 'cy', 'r', 'rx', 'ry', 'x', 'y', 'x1', 'x2', 'y1', 'y2', 'dx', 'dy',
    'points', 'pathlength', 'opacity', 'fill-opacity', 'fill-rule',
    'clip-rule', 'clip-path', 'text-anchor', 'textlength', 'lengthadjust',
    'rotate', 'startoffset', 'method', 'spacing', 'side',
    // SVG text and paint.
    'font-size', 'font-family', 'font-weight', 'font-style', 'font-variant',
    'font-stretch', 'letter-spacing', 'word-spacing', 'text-decoration',
    'dominant-baseline', 'alignment-baseline', 'baseline-shift',
    'writing-mode', 'direction', 'unicode-bidi', 'paint-order',
    'vector-effect', 'shape-rendering', 'text-rendering', 'image-rendering',
    'color-interpolation', 'color-interpolation-filters', 'visibility',
    'display', 'overflow', 'pointer-events', 'cursor',
    // Gradients, patterns, clip paths, masks and markers.
    'preserveaspectratio', 'offset', 'stop-color', 'stop-opacity',
    'gradientunits', 'gradienttransform', 'spreadmethod', 'fx', 'fy', 'fr',
    'patternunits', 'patterncontentunits', 'patterntransform',
    'clippathunits', 'maskunits', 'maskcontentunits',
    'marker-end', 'marker-start', 'marker-mid', 'markerwidth', 'markerheight',
    'markerunits', 'orient', 'refx', 'refy',
    // Filters.
    'filter', 'filterunits', 'primitiveunits', 'in', 'in2', 'result',
    'stddeviation', 'flood-color', 'flood-opacity', 'lighting-color',
    'mode', 'operator', 'values', 'k1', 'k2', 'k3', 'k4', 'tablevalues',
    'slope', 'intercept', 'amplitude', 'exponent', 'radius',
    'basefrequency', 'numoctaves', 'seed', 'stitchtiles',
    'xchannelselector', 'ychannelselector', 'order', 'kernelmatrix',
    'divisor', 'bias', 'targetx', 'targety', 'edgemode', 'preservealpha',
    'surfacescale', 'diffuseconstant', 'specularconstant',
    'specularexponent', 'limitingconeangle', 'pointsatx', 'pointsaty',
    'pointsatz', 'z', 'scale', 'azimuth', 'elevation'
  ];
  const allowedTags = {};
  tags.forEach(function (tag) { allowedTags[tag] = true; });
  const allowedAttrs = {};
  attrs.forEach(function (name) { allowedAttrs[name] = true; });

  // Inline media is the one place a data: URL is allowed, and only on the
  // tags that play or show it. Elsewhere a URL that names a scheme must name
  // a safe one; relative URLs stay allowed.
  const mediaTags = {
    img: true, image: true, audio: true, video: true, source: true,
    track: true
  };
  // A browser ignores leading control and space characters in a URL before
  // it reads the scheme, and that covers DEL and the Unicode spaces as well
  // as the ASCII ones, so all of them are dropped here.
  const isBlank = function (code) {
    return (
      code <= 0x20 ||
      (code >= 0x7f && code <= 0xa0) ||
      code === 0x1680 ||
      (code >= 0x2000 && code <= 0x200b) ||
      code === 0x2028 ||
      code === 0x2029 ||
      code === 0x202f ||
      code === 0x205f ||
      code === 0x3000 ||
      code === 0xfeff
    );
  };
  // A data: URL is kept only on the tag that shows it and only for the media
  // type that tag expects, so a data:text/html payload never survives.
  const dataTypes = {
    img: ['image/'],
    image: ['image/'],
    audio: ['audio/'],
    video: ['video/', 'image/'],
    source: ['audio/', 'video/', 'image/'],
    track: ['text/vtt']
  };
  // An SVG document is not an image here: it is markup that can carry script,
  // so it is refused even on an img or an SVG image element.
  const refusedMime = { 'image/svg+xml': true };
  const safeData = function (url, tag) {
    const types = dataTypes[tag];
    if (!types) return false;
    const head = url.slice(5);
    const comma = head.indexOf(',');
    const mime = (comma === -1 ? head : head.slice(0, comma))
      .split(';')[0]
      .trim()
      .toLowerCase();
    if (refusedMime[mime]) return false;
    return types.some(function (type) {
      return mime.indexOf(type) === 0;
    });
  };
  const safeUrl = function (value, tag) {
    const raw = String(value);
    let url = '';
    for (let i = 0; i < raw.length; i++) {
      const code = raw.charCodeAt(i);
      if (!isBlank(code)) url += raw.charAt(i);
    }
    const scheme = url.match(/^([a-z][a-z0-9+.-]*):/i);
    if (!scheme) return true;
    const name = scheme[1].toLowerCase();
    if (name === 'http' || name === 'https' || name === 'mailto') return true;
    if (name === 'blob' && mediaTags[tag]) return true;
    return name === 'data' && safeData(url, tag);
  };
  // CSS escapes hide the words checked below: `@\69 mport` is `@import` to
  // the browser. Decode them first, then test the decoded text. A newline is
  // preprocessed before escapes are read (CSS Syntax 3, 3.3), so `\72\r\n`
  // consumes the whole CRLF and leaves no stray `\n` behind.
  const decodeCss = function (css) {
    const text = String(css).replace(/\r\n|[\r\f]/g, '\n');
    const escape = /\\([0-9a-fA-F]{1,6}[ \t\n]?|[\s\S])/g;
    return text.replace(escape, function (m, body) {
      if (!/^[0-9a-fA-F]/.test(body)) return body;
      const code = parseInt(body.replace(/[ \t\n]+$/, ''), 16);
      if (!code || code > 0x10ffff) return '\ufffd';
      try {
        return String.fromCodePoint(code);
      } catch (e) {
        return '';
      }
    });
  };
  // A CSS url() may only name a local fragment or an inline raster image. An
  // SVG data URL is markup that can carry script, so it is refused here the
  // same way it is refused on an img or an SVG image element.
  const safeCssUrl = function (entry) {
    const value = entry.replace(/^url\s*\(\s*['"]?/i, '').replace(/^['"]/, '');
    if (value.charAt(0) === '#') return true;
    if (!/^data:/i.test(value)) return false;
    const head = value.slice(5);
    const comma = head.indexOf(',');
    const mime = (comma === -1 ? head : head.slice(0, comma))
      .split(';')[0]
      .trim()
      .toLowerCase();
    if (refusedMime[mime]) return false;
    return mime.indexOf('image/') === 0;
  };
  // CSS may not fetch anything except an inline image or a local fragment.
  const safeCss = function (value) {
    const css = decodeCss(String(value));
    if (/@import/i.test(css) || /expression\s*\(/i.test(css)) return false;
    if (/behavior\s*:|-moz-binding/i.test(css)) return false;
    // image-set() and src() name resources without a url() wrapper, and a
    // CSS-escaped spelling reaches here already decoded.
    if (/image-set\s*\(/i.test(css) || /(^|[^\w-])src\s*\(/i.test(css)) {
      return false;
    }
    const urls = css.match(/url\s*\(\s*['"]?[^'")]*/gi) || [];
    return urls.every(safeCssUrl);
  };

  // Markup the browser cannot parse or serialize (for example absurd nesting)
  // is shown as text rather than dropped.
  const asText = function (value) {
    return String(value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  };
  let doc;
  try {
    doc = new DOMParser().parseFromString(source, 'text/html');
  } catch (e) {
    return asText(source);
  }
  // A leading <style> is parsed into the head; keep it with the pane content,
  // in the order it appeared, so later rules still override earlier ones.
  const headNodes = Array.prototype.slice.call(doc.head.childNodes);
  if (headNodes.length > 0) {
    const first = doc.body.firstChild;
    headNodes.forEach(function (node) {
      doc.body.insertBefore(node, first);
    });
  }
  const stack = [doc.body];
  while (stack.length > 0) {
    const node = stack.pop();
    Array.prototype.slice.call(node.childNodes).forEach(function (child) {
      if (child.nodeType === 8) {
        node.removeChild(child);
        return;
      }
      if (child.nodeType !== 1) return;
      const tag = child.tagName.toLowerCase();
      const isStyle = tag === 'style';
      if (
        !allowedTags[tag] ||
        dropped[tag] ||
        (isStyle && !safeCss(child.textContent || ''))
      ) {
        node.removeChild(child);
        return;
      }
      Array.prototype.slice.call(child.attributes).forEach(function (attr) {
        const name = attr.name.toLowerCase();
        const value = attr.value;
        // poster fetches a URL as well, so it takes the same check.
        const urlAttr =
          name === 'href' ||
          name === 'src' ||
          name === 'xlink:href' ||
          name === 'poster';
        if (
          !allowedAttrs[name] &&
          name.indexOf('aria-') !== 0
        ) {
          child.removeAttribute(attr.name);
          return;
        }
        // Presentation attributes such as fill, filter or cursor take a
        // url() too, so anything that names one gets the CSS check. The gate
        // runs on the decoded value, since u\72l( is url( to the browser, and
        // it covers the fetch functions that skip a url() wrapper.
        const decoded = decodeCss(String(value));
        const cssValue = name === 'style' ||
          /url\s*\(|image-set\s*\(|(^|[^\w-])src\s*\(/i.test(decoded);
        if (
          name.indexOf('on') === 0 ||
          (urlAttr && !safeUrl(value, tag)) ||
          (cssValue && !safeCss(value))
        ) {
          child.removeAttribute(attr.name);
        }
      });
      stack.push(child);
    });
  }
  try {
    return doc.body.innerHTML;
  } catch (e) {
    return asText(source);
  }
}

export { sanitizeHtml };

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

const sanitizeHtml = ${sanitizeHtml.toString()};

function mkEl(tag, cls) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  return e;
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
    d.innerHTML = sanitizeHtml(c ? String(c) : '');
    pc.appendChild(d);
    return;
  }

  // SVG
  if (t === 'svg') {
    const raw = c ? (c.content || (typeof c === 'string' ? c : '')) : '';
    const d = mkEl('div', 'pad');
    d.style.textAlign = 'center';
    d.innerHTML = sanitizeHtml(raw);
    const s = d.querySelector('svg');
    if (s) { s.style.maxWidth = '100%'; s.style.height = 'auto'; }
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

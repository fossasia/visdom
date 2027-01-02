/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

// Loaded on demand by PlotPane: jsPDF and the fonts are large, and only needed
// when someone exports a PDF.
import openSans from '@expo-google-fonts/open-sans/400Regular/OpenSans_400Regular.ttf';
import openSansItalic from '@expo-google-fonts/open-sans/400Regular_Italic/OpenSans_400Regular_Italic.ttf';
import openSansBold from '@expo-google-fonts/open-sans/700Bold/OpenSans_700Bold.ttf';
import openSansBoldItalic from '@expo-google-fonts/open-sans/700Bold_Italic/OpenSans_700Bold_Italic.ttf';
import { jsPDF } from 'jspdf';
import { svg2pdf } from 'svg2pdf.js';

const SVG_NS = 'http://www.w3.org/2000/svg';
const PX_TO_PT = 72 / 96;
const TEXT_IMAGE_DPI = 600;
const PDF_FONT = 'VisdomPdf';
const FONT_FACES = [
  { data: openSans, weight: 'normal', style: 'normal', pdf: 'normal' },
  { data: openSansItalic, weight: 'normal', style: 'italic', pdf: 'italic' },
  { data: openSansBold, weight: 'bold', style: 'normal', pdf: 'bold' },
  {
    data: openSansBoldItalic,
    weight: 'bold',
    style: 'italic',
    pdf: 'bolditalic',
  },
];
// Families drawn with the embedded font. Text in any other family is kept as
// an image, so that it still looks the way its author asked for.
const SANS_FAMILY =
  /^(open sans|verdana|arial|helvetica|helvetica neue|sans-serif)$/i;
// Combining marks and right-to-left scripts need shaping, which jsPDF lacks.
const NEEDS_SHAPING = /[\u0300-\u036f\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufeff]/;
const ZERO_WIDTH = /[\u200b\u200e\u200f]/g;

let fontsReady = null;

// The browser lays the text out with the font that ends up in the PDF, so the
// positions read back from it are the ones the PDF needs.
function loadFonts() {
  if (!fontsReady) {
    fontsReady = Promise.all(
      FONT_FACES.map(({ data, weight, style }) =>
        new FontFace(PDF_FONT, `url(${data})`, { weight, style })
          .load()
          .then((face) => document.fonts.add(face))
      )
    ).catch((err) => {
      fontsReady = null;
      throw err;
    });
  }
  return fontsReady;
}

function addPdfFonts(doc) {
  FONT_FACES.forEach(({ data, pdf }) => {
    const file = `${PDF_FONT}-${pdf}.ttf`;
    doc.addFileToVFS(file, data.slice(data.indexOf(',') + 1));
    doc.addFont(file, PDF_FONT, pdf);
  });
  doc.setFont(PDF_FONT, 'normal');
  return doc.getFont().metadata.cmap.unicode.codeMap;
}

function plotToSvg(plot) {
  return Plotly.toImage(plot, { format: 'svg' }).then((url) => {
    const markup = decodeURIComponent(url.slice(url.indexOf(',') + 1));
    const svg = new DOMParser().parseFromString(
      markup,
      'image/svg+xml'
    ).documentElement;
    if (svg.nodeName !== 'svg') throw new Error('Plotly returned no SVG');
    return document.importNode(svg, true);
  });
}

// Plotly gives MathJax labels a width in ex, which svg2pdf reads as px. MathJax
// also strokes glyphs with width 0, which PDF draws as a hairline.
function fixMathLabels(root) {
  root.querySelectorAll('svg').forEach((el) => {
    const width = el.width.baseVal.value;
    const height = el.height.baseVal.value;
    el.setAttribute('width', width);
    el.setAttribute('height', height);
  });
  root.querySelectorAll('[stroke-width="0"]').forEach((el) => {
    el.setAttribute('stroke', 'none');
  });
}

// svg2pdf applies the transform inside a clipPath once more on every reuse of
// that clipPath, so each use gets its own copy.
function separateClipPaths(root) {
  const uses = {};
  root.querySelectorAll('[clip-path]').forEach((el) => {
    const match = /#([^"')]+)/.exec(el.getAttribute('clip-path'));
    const clip = match && root.querySelector(`#${CSS.escape(match[1])}`);
    if (!clip || !clip.querySelector('[transform]')) return;
    uses[clip.id] = (uses[clip.id] || 0) + 1;
    if (uses[clip.id] === 1) return;
    const copy = clip.cloneNode(true);
    copy.id = `${clip.id}-${uses[clip.id]}`;
    clip.after(copy);
    el.setAttribute('clip-path', `url(#${copy.id})`);
  });
}

// svg2pdf paints a gradient with a single opacity, so one that fades out would
// cover the data behind it. The caller falls back to an image.
function rejectFadingGradients(root) {
  root
    .querySelectorAll('linearGradient, radialGradient')
    .forEach((gradient) => {
      const opacities = new Set(
        [...gradient.querySelectorAll('stop')].map((stop) =>
          Number(getComputedStyle(stop).stopOpacity)
        )
      );
      if (opacities.size > 1 || opacities.has(0)) {
        throw new Error('Gradients that fade out need an image export');
      }
    });
}

// svg2pdf draws an SVG picture at its own size, not at the size the plot gives
// it. The caller falls back to an image.
function rejectSvgPictures(root) {
  if (root.querySelector('image[*|href^="data:image/svg"]')) {
    throw new Error('SVG pictures need an image export');
  }
}

function isHidden(text) {
  return (
    text.getClientRects().length === 0 ||
    getComputedStyle(text).visibility !== 'visible'
  );
}

// Styles that would be lost in the PDF text.
function hasTextEffects(text) {
  return [text, ...text.querySelectorAll('*')].some((el) => {
    const style = getComputedStyle(el);
    return (
      style.textDecorationLine !== 'none' ||
      style.textShadow !== 'none' ||
      style.textTransform !== 'none' ||
      style.fontVariantCaps !== 'normal'
    );
  });
}

function textNodesOf(el) {
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  return nodes;
}

// Whether the PDF font can write these characters.
function canWrite(text, nodes, glyphs) {
  return (
    !NEEDS_SHAPING.test(text.textContent) &&
    nodes.every((node) =>
      [...node.data].every((c) => c === '\n' || glyphs[c.codePointAt(0)])
    )
  );
}

// Whether the PDF text would also look like the text on screen.
function looksTheSame(text, nodes) {
  if (hasTextEffects(text)) return false;
  return nodes.every((node) => {
    const family = getComputedStyle(node.parentNode).fontFamily.split(',')[0];
    return SANS_FAMILY.test(family.replace(/["']/g, '').trim());
  });
}

async function textToImage(text) {
  const box = text.getBBox();
  if (!box.width || !box.height) return null;
  const shadow = getComputedStyle(text).textShadow;
  const shadowLengths = (shadow.match(/[\d.]+px/g) || []).map(parseFloat);
  // the bounding box does not include the shadow: its offset plus its blur
  const pad = 2 + 2 * Math.max(0, ...shadowLengths);
  const area = {
    x: box.x - pad,
    y: box.y - pad,
    width: box.width + 2 * pad,
    height: box.height + 2 * pad,
  };
  const scale = TEXT_IMAGE_DPI / 96;
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('width', area.width * scale);
  svg.setAttribute('height', area.height * scale);
  svg.setAttribute(
    'viewBox',
    `${area.x} ${area.y} ${area.width} ${area.height}`
  );
  const copy = text.cloneNode(true);
  copy.removeAttribute('transform');
  // browsers do not enlarge the shadow of SVG text along with the text
  copy.style.textShadow = shadow.replace(
    /[\d.]+px/g,
    (length) => `${parseFloat(length) * scale}px`
  );
  svg.appendChild(copy);

  const picture = new Image();
  picture.src =
    'data:image/svg+xml;charset=utf-8,' +
    encodeURIComponent(new XMLSerializer().serializeToString(svg));
  await picture.decode();
  const canvas = document.createElement('canvas');
  canvas.width = Math.ceil(area.width * scale);
  canvas.height = Math.ceil(area.height * scale);
  canvas.getContext('2d').drawImage(picture, 0, 0, canvas.width, canvas.height);

  const image = document.createElementNS(SVG_NS, 'image');
  image.setAttribute('href', canvas.toDataURL('image/png'));
  Object.entries(area).forEach(([name, value]) =>
    image.setAttribute(name, value)
  );
  if (text.hasAttribute('transform')) {
    image.setAttribute('transform', text.getAttribute('transform'));
  }
  return image;
}

// How much `words` in `font` have to be scaled to become `width` px wide.
function scaleToWidth(words, font, width) {
  const context = document.createElement('canvas').getContext('2d');
  context.font = font;
  context.fontKerning = 'none';
  return width / context.measureText(words).width;
}

// svg2pdf drops nested tspans, which is how Plotly writes the exponent of a log
// axis tick. Write every run as a text element of its own, at the position the
// browser gave it. Invisible runs lie over an image of the same text, so that
// it can still be selected and searched.
function splitTextRuns(text, nodes, invisible = false) {
  const group = document.createElementNS(SVG_NS, 'g');
  if (text.hasAttribute('transform')) {
    group.setAttribute('transform', text.getAttribute('transform'));
  }
  group.setAttribute('opacity', getComputedStyle(text).opacity);
  let offset = 0;
  nodes.forEach((node) => {
    if (node.data.trim()) {
      const start = text.getStartPositionOfChar(offset);
      const style = getComputedStyle(node.parentNode);
      const el = document.createElementNS(SVG_NS, 'text');
      el.textContent = node.data;
      el.setAttribute('xml:space', 'preserve');
      el.setAttribute('text-anchor', 'start');
      el.setAttribute('x', start.x);
      el.setAttribute('y', start.y);
      el.setAttribute('font-family', PDF_FONT);
      const weight = Number(style.fontWeight) >= 600 ? 'bold' : 'normal';
      const slant = style.fontStyle === 'normal' ? 'normal' : 'italic';
      el.setAttribute('font-weight', weight);
      el.setAttribute('font-style', slant);
      let size = style.fontSize;
      if (invisible) {
        // the run has to be as wide as in the image, whose font may differ
        const end = text.getEndPositionOfChar(offset + node.data.length - 1);
        const font = `${slant} ${weight} ${size} ${PDF_FONT}`;
        const scale = scaleToWidth(node.data, font, end.x - start.x);
        size = `${parseFloat(size) * scale}px`;
        el.setAttribute('fill', 'none');
      } else {
        el.setAttribute('fill', style.fill);
        el.setAttribute('fill-opacity', style.fillOpacity);
      }
      el.setAttribute('font-size', size);
      group.appendChild(el);
    }
    offset += node.data.length;
  });
  return group;
}

async function replaceWithImage(text, nodes, glyphs) {
  const image = await textToImage(text);
  if (!image) return;
  if (!canWrite(text, nodes, glyphs)) {
    text.replaceWith(image);
    return;
  }
  // measured in the label's own font, so the runs lie where the image has them
  const runs = splitTextRuns(text, nodes, true);
  text.replaceWith(image, runs);
}

async function prepareText(root, glyphs) {
  const embedded = [];
  for (const text of root.querySelectorAll('text')) {
    if (isHidden(text)) {
      text.remove();
      continue;
    }
    textNodesOf(text).forEach((node) => {
      node.data = node.data.replace(ZERO_WIDTH, '');
    });
    const nodes = textNodesOf(text);
    if (canWrite(text, nodes, glyphs) && looksTheSame(text, nodes)) {
      embedded.push([text, nodes]);
    } else {
      await replaceWithImage(text, nodes, glyphs);
    }
  }
  embedded.forEach(([text]) => {
    [text, ...text.querySelectorAll('tspan')].forEach((el) => {
      el.style.fontFamily = PDF_FONT;
      el.style.fontKerning = 'none';
      el.style.fontVariantLigatures = 'none';
    });
  });
  embedded.forEach(([text, nodes]) =>
    text.replaceWith(splitTextRuns(text, nodes))
  );
}

// `plot` is a copy made by copyPlot().
export async function plotToPdfBlob(plot) {
  const [svg] = await Promise.all([plotToSvg(plot), loadFonts()]);
  const width = svg.width.baseVal.value;
  const height = svg.height.baseVal.value;
  const size = [width * PX_TO_PT, height * PX_TO_PT];
  const doc = new jsPDF({
    unit: 'pt',
    format: size,
    orientation: width > height ? 'landscape' : 'portrait',
    compress: true,
    putOnlyUsedFonts: true,
  });
  const glyphs = addPdfFonts(doc);

  // Measuring text needs a rendered element. The shadow root keeps the page's
  // styles off it, and the font matches the one a standalone SVG starts from.
  const host = document.createElement('div');
  host.style.cssText =
    'all: initial; position: fixed; left: -99999px; top: 0; font: 16px serif;';
  host.attachShadow({ mode: 'open' }).appendChild(svg);
  document.body.appendChild(host);
  try {
    rejectFadingGradients(svg);
    rejectSvgPictures(svg);
    fixMathLabels(svg);
    separateClipPaths(svg);
    await prepareText(svg, glyphs);
    await svg2pdf(svg, doc, { x: 0, y: 0, width: size[0], height: size[1] });
  } finally {
    host.remove();
  }
  return doc.output('blob');
}

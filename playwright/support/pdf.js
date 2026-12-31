/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const zlib = require('zlib');

function readObjects(source) {
  const objects = {};
  for (const [, id, body] of source.matchAll(
    /(?:^|\n)(\d+) 0 obj\r?\n([\s\S]*?)\r?\nendobj/g
  )) {
    const stream = /stream\r?\n([\s\S]*?)\r?\nendstream/.exec(body);
    const bytes = stream && Buffer.from(stream[1], 'latin1');
    objects[id] = {
      dict: stream ? body.slice(0, stream.index) : body,
      text:
        bytes &&
        (body.includes('/FlateDecode')
          ? zlib.inflateSync(bytes).toString('latin1')
          : stream[1]),
    };
  }
  return objects;
}

// jsPDF writes one "<glyph><unicode>" pair per line.
function readGlyphMap(cmap) {
  const glyphs = {};
  for (const [, block] of cmap.matchAll(/beginbfchar([\s\S]*?)endbfchar/g)) {
    for (const [, glyph, code] of block.matchAll(
      /^<([0-9a-f]+)>\s*<([0-9a-f]+)>$/gim
    )) {
      glyphs[parseInt(glyph, 16)] = String.fromCodePoint(parseInt(code, 16));
    }
  }
  return glyphs;
}

// Follows the transforms in a page and notes where something is drawn: the
// points of every stroked path with its colour, and the scale of every symbol.
function readDrawings(content) {
  const strokes = [];
  const symbolScales = [];
  const stack = [];
  let state = { scale: 1, color: null };
  let points = [];
  for (const line of content.split(/\r?\n/)) {
    const values = line.split(' ');
    const operator = values.pop();
    if (operator === 'q') stack.push({ ...state });
    else if (operator === 'Q') state = stack.pop();
    else if (operator === 'cm') state.scale *= Number(values[0]);
    else if (operator === 'RG') state.color = values.map(Number).join(' ');
    else if (operator === 'm') points = [values.map(Number)];
    else if (operator === 'l') points.push(values.map(Number));
    else if (operator === 'S') strokes.push({ color: state.color, points });
    else if (operator === 'Do') symbolScales.push(state.scale);
  }
  return { strokes, symbolScales };
}

/** Reads just enough of a jsPDF file to check what an export contains. */
function readPdf(buffer) {
  const objects = readObjects(buffer.toString('latin1'));
  const all = Object.values(objects);
  const fontIds = {};
  all.forEach(({ dict }) => {
    const fonts = /\/Font <<([\s\S]*?)>>/.exec(dict);
    if (!fonts) return;
    for (const [, name, id] of fonts[1].matchAll(/\/(F\d+) (\d+) 0 R/g)) {
      fontIds[name] = id;
    }
  });
  const glyphMaps = {};
  Object.entries(fontIds).forEach(([name, id]) => {
    const ref = /\/ToUnicode (\d+) 0 R/.exec(objects[id].dict);
    if (ref) glyphMaps[name] = readGlyphMap(objects[ref[1]].text);
  });

  const page = all.find(({ dict }) => /\/Type \/Page\b(?!s)/.test(dict));
  const contentId = /\/Contents (\d+) 0 R/.exec(page.dict)[1];
  const texts = [];
  const hiddenTexts = [];
  let font = null;
  let mode = '0';
  for (const [, name, newMode, hex] of objects[contentId].text.matchAll(
    /\/(F\d+) [\d.]+ Tf|(\d) Tr\b|<([0-9a-f]+)> Tj/gi
  )) {
    if (name) {
      font = name;
    } else if (newMode) {
      mode = newMode;
    } else {
      const text = hex
        .match(/.{4}/g)
        .map((glyph) => glyphMaps[font][parseInt(glyph, 16)])
        .join('');
      texts.push(text);
      if (mode === '3') hiddenTexts.push(text);
    }
  }

  const images = all.filter(({ dict }) => dict.includes('/Subtype /Image'));
  const [, , width, height] = /\/MediaBox \[([^\]]+)\]/
    .exec(page.dict)[1]
    .split(' ')
    .map(Number);
  return {
    width,
    height,
    ...readDrawings(objects[contentId].text),
    texts,
    // written without being painted: it lies over an image of the same words
    hiddenTexts,
    // the transparency of an image is stored as a second image, its mask
    images:
      images.length -
      images.filter(({ dict }) => dict.includes('/SMask')).length,
    fonts: Object.keys(fontIds).length,
    embeddedFonts: all.filter(({ dict }) => dict.includes('/FontFile2')).length,
  };
}

module.exports = { readPdf };

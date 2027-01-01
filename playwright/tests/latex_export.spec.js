/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

const { test, expect } = require('@playwright/test');
const { readFileSync } = require('fs');
const { resolve } = require('path');

let buildLatexSnippet;
let buildLatexTableSnippet;
let copyTextToClipboard;

test.beforeAll(async () => {
  // Load the dependency-free ES module from this CommonJS test suite.
  const source = readFileSync(
    resolve(__dirname, '../../js/panes/utils/LatexExport.js'),
    'utf8'
  );
  const moduleExports = await import(
    'data:text/javascript;base64,' + Buffer.from(source).toString('base64')
  );
  buildLatexSnippet = moduleExports.buildLatexSnippet;
  buildLatexTableSnippet = moduleExports.buildLatexTableSnippet;
  copyTextToClipboard = moduleExports.copyTextToClipboard;
});

function expectEmptyCaptionBeforeLabel(latex, label) {
  const lines = latex.split('\n').map((line) => line.trim());
  const index = lines.indexOf('\\label{' + label + '}');
  expect(index).toBeGreaterThan(0);
  expect(lines[index - 1]).toBe('\\caption{}');
}

for (const style of ['ieee', 'springer', 'generic']) {
  test(style + ' exports an empty figure caption before its label', () => {
    for (const caption of [undefined, '', '   ']) {
      const latex = buildLatexSnippet(style, { contentID: 'sample', caption });
      expect(latex).not.toContain('TODO: add caption');
      expectEmptyCaptionBeforeLabel(latex, 'fig:sample');
    }
  });

  test(style + ' exports an empty table caption before its label', () => {
    const latex = buildLatexTableSnippet(style, {
      contentID: 'sample',
      headers: ['value'],
      rows: [[1]],
    });
    expect(latex).not.toContain('TODO: add caption');
    expectEmptyCaptionBeforeLabel(latex, 'tab:sample');
  });

  test(style + ' preserves and escapes supplied captions', () => {
    const latex = buildLatexSnippet(style, {
      contentID: 'sample',
      caption: 'Accuracy 90%',
    });
    expect(latex).toContain('\\caption{Accuracy 90\\%}');
  });

  test(style + ' retains labels for compared images', () => {
    const latex = buildLatexSnippet(style, {
      contentID: 'sample',
      images: [{ id: 'first' }, { id: 'second' }],
    });
    expect(latex).not.toContain('TODO: add caption');
    if (style === 'generic') {
      expect(latex.split('\\textbf{}')).toHaveLength(3);
    } else {
      expect(latex).toContain('\\label{fig:sample-1}');
      expect(latex).toContain('\\label{fig:sample-2}');
    }
    expectEmptyCaptionBeforeLabel(latex, 'fig:sample');
  });
}

test('copyTextToClipboard removes temporary textarea when execCommand throws', async () => {
  const originalDocument = global.document;
  const originalWindow = global.window;
  const originalNavigator = global.navigator;
  const children = [];
  const textarea = {
    value: '',
    style: {},
    parentNode: null,
    setAttribute() {},
    focus() {},
    select() {},
    setSelectionRange() {},
  };

  global.window = { isSecureContext: false };
  global.navigator = {};
  global.document = {
    createElement(tag) {
      expect(tag).toBe('textarea');
      return textarea;
    },
    body: {
      appendChild(node) {
        children.push(node);
        node.parentNode = this;
      },
      removeChild(node) {
        const index = children.indexOf(node);
        if (index !== -1) children.splice(index, 1);
        node.parentNode = null;
      },
    },
    execCommand() {
      throw new Error('copy blocked');
    },
  };

  try {
    await expect(copyTextToClipboard('sample')).rejects.toThrow('copy blocked');
    expect(children).toHaveLength(0);
    expect(textarea.parentNode).toBeNull();
  } finally {
    global.document = originalDocument;
    global.window = originalWindow;
    global.navigator = originalNavigator;
  }
});

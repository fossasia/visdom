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

function installFakeDocument({ onFocus } = {}) {
  const body = {
    children: [],
    appendChild(element) {
      this.children.push(element);
      element.parentNode = this;
    },
    removeChild(element) {
      const index = this.children.indexOf(element);
      if (index >= 0) {
        this.children.splice(index, 1);
        element.parentNode = null;
      }
    },
  };
  const installed = {
    document: {
      body,
      createElement() {
        return {
          style: {},
          value: '',
          parentNode: null,
          setAttribute() {},
          focus() {
            if (onFocus) {
              onFocus();
            }
          },
          select() {},
          setSelectionRange() {},
        };
      },
      execCommand() {
        return true;
      },
    },
    navigator: {},
    window: {},
  };
  // Node exposes navigator as a getter on the global object, so the globals
  // are swapped through their property descriptors rather than assigned.
  const previous = {};
  for (const key of Object.keys(installed)) {
    previous[key] = Object.getOwnPropertyDescriptor(global, key);
    Object.defineProperty(global, key, {
      value: installed[key],
      configurable: true,
      writable: true,
    });
  }
  return {
    body,
    restore() {
      for (const key of Object.keys(installed)) {
        if (previous[key]) {
          Object.defineProperty(global, key, previous[key]);
        } else {
          delete global[key];
        }
      }
    },
  };
}

test('a copy that throws leaves no temporary textarea behind', async () => {
  const env = installFakeDocument({
    onFocus: () => {
      throw new Error('focus blocked');
    },
  });
  try {
    await expect(copyTextToClipboard('text')).rejects.toThrow('focus blocked');
    expect(env.body.children).toHaveLength(0);
  } finally {
    env.restore();
  }
});

test('a refused copy leaves no temporary textarea behind', async () => {
  const env = installFakeDocument();
  global.document.execCommand = () => false;
  try {
    await expect(copyTextToClipboard('text')).rejects.toThrow('returned false');
    expect(env.body.children).toHaveLength(0);
  } finally {
    env.restore();
  }
});

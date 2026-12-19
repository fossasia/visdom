// SPDX-License-Identifier: Apache-2.0

import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  isTrustedReadyForReview,
  prMatchesWorkflowRun,
  readArtifactPrNumber,
  resolveWorkflowRunPr,
} from './workflow-run-pr.mjs';

function makeContext({ run }) {
  return {
    eventName: 'workflow_run',
    repo: { owner: 'fossasia', repo: 'eventyay' },
    payload: { workflow_run: run },
  };
}

function makeFakeGithub({ jobs = [{ conclusion: 'success' }], prs = {}, listed = [], commitPrs = [] } = {}) {
  return {
    rest: {
      actions: {
        listJobsForWorkflowRun: async () => ({ data: { jobs } }),
      },
      pulls: {
        get: async ({ pull_number }) => {
          const pr = prs[pull_number];
          if (!pr) {
            const err = new Error('Not Found');
            err.status = 404;
            throw err;
          }
          return { data: pr };
        },
        list: async () => listed,
      },
      repos: {
        listPullRequestsAssociatedWithCommit: async () => ({ data: commitPrs }),
      },
    },
    paginate: async (fn, args) => fn(args),
  };
}

test('readArtifactPrNumber accepts strictly positive safe integers only', () => {
  const dir = mkdtempSync(join(tmpdir(), 'wf-pr-'));
  try {
    const file = join(dir, 'NR');
    assert.equal(readArtifactPrNumber(file), null);

    for (const bad of ['0', '-5', '1.5', '9007199254740992', 'abc', '12\nextra', '']) {
      writeFileSync(file, bad);
      assert.equal(readArtifactPrNumber(file), null, `expected null for ${JSON.stringify(bad)}`);
    }

    writeFileSync(file, '42\n');
    assert.equal(readArtifactPrNumber(file), 42);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('prMatchesWorkflowRun rejects branch-only matches when SHA or fork repo differs', () => {
  const run = {
    head_sha: 'aaaa1111',
    head_branch: 'fix',
    repository: { id: 1 },
    head_repository: { id: 200 },
    pull_requests: [],
  };

  assert.equal(
    prMatchesWorkflowRun({ number: 42, head: { sha: 'bbbb2222', ref: 'fix', repo: { id: 200 } } }, run),
    false,
  );
  assert.equal(
    prMatchesWorkflowRun({ number: 42, head: { sha: 'aaaa1111', ref: 'fix', repo: { id: 999 } } }, run),
    false,
  );
  assert.equal(
    prMatchesWorkflowRun({ number: 42, head: { sha: 'aaaa1111', ref: 'other', repo: { id: 200 } } }, run),
    false,
  );
  assert.equal(
    prMatchesWorkflowRun({ number: 42, head: { sha: 'aaaa1111', ref: 'fix', repo: { id: 200 } } }, run),
    true,
  );
});

test('resolveWorkflowRunPr returns skipped when trigger jobs were all skipped', async () => {
  const github = makeFakeGithub({
    jobs: [{ conclusion: 'skipped' }],
    prs: { 10: { number: 10, head: { sha: 'abc', ref: 'main', repo: { id: 1 } } } },
  });
  const res = await resolveWorkflowRunPr({
    github,
    context: makeContext({
      run: {
        id: 500,
        conclusion: 'success',
        head_sha: 'abc',
        head_branch: 'main',
        repository: { id: 1 },
        head_repository: { id: 1 },
        pull_requests: [{ number: 10, base: { repo: { id: 1 } } }],
      },
    }),
    prFile: '/nonexistent/NR',
  });
  assert.equal(res.status, 'skipped');
  assert.equal(res.pr, null);
});

test('resolveWorkflowRunPr rejects spoofed artifact PR sharing a branch name and falls back to real PR', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'wf-pr-'));
  try {
    const file = join(dir, 'NR');
    writeFileSync(file, '42\n');

    const victimPr = { number: 42, head: { sha: 'victimsha', ref: 'fix', repo: { id: 300 } } };
    const attackerPr = { number: 99, head: { sha: 'attackersha', ref: 'fix', repo: { id: 200 } } };
    const warnings = [];
    const github = makeFakeGithub({
      prs: { 42: victimPr, 99: attackerPr },
      listed: [attackerPr],
    });
    const res = await resolveWorkflowRunPr({
      github,
      context: makeContext({
        run: {
          id: 501,
          conclusion: 'success',
          head_sha: 'attackersha',
          head_branch: 'fix',
          repository: { id: 1 },
          head_repository: { id: 200, owner: { login: 'attacker' } },
          pull_requests: [],
        },
      }),
      core: { warning: (m) => warnings.push(m), info: () => {} },
      prFile: file,
    });

    assert.equal(res.status, 'resolved');
    assert.equal(res.pr.number, 99);
    assert.equal(res.source, 'pulls.list');
    assert.equal(warnings.length, 1);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('resolveWorkflowRunPr refuses ambiguous fallback when multiple PRs share the same head', async () => {
  const prMain = { number: 11, base: { ref: 'main' }, head: { sha: 'sharedsha', ref: 'fix', repo: { id: 200 } } };
  const prDev = { number: 12, base: { ref: 'dev' }, head: { sha: 'sharedsha', ref: 'fix', repo: { id: 200 } } };
  const warnings = [];
  const github = makeFakeGithub({
    prs: { 11: prMain, 12: prDev },
    listed: [prDev, prMain],
  });
  const res = await resolveWorkflowRunPr({
    github,
    context: makeContext({
      run: {
        id: 504,
        conclusion: 'failure',
        head_sha: 'sharedsha',
        head_branch: 'fix',
        repository: { id: 1 },
        head_repository: { id: 200, owner: { login: 'forkuser' } },
        pull_requests: [],
      },
    }),
    core: { warning: (m) => warnings.push(m), info: () => {} },
    prFile: '/nonexistent/NR',
  });
  assert.equal(res.status, 'ambiguous');
  assert.equal(res.pr, null);
  assert.equal(warnings.length, 1);
});

test('resolveWorkflowRunPr recovers missing artifact via commit lookup for fork PRs', async () => {
  const forkPr = { number: 77, merged: true, head: { sha: 'mergedsha', ref: 'patch-1', repo: { id: 400 } } };
  const github = makeFakeGithub({
    prs: { 77: forkPr },
    commitPrs: [forkPr],
  });
  const res = await resolveWorkflowRunPr({
    github,
    context: makeContext({
      run: {
        id: 502,
        conclusion: 'failure',
        head_sha: 'mergedsha',
        head_branch: 'patch-1',
        repository: { id: 1 },
        head_repository: { id: 1 },
        pull_requests: [],
      },
    }),
    prFile: '/nonexistent/NR',
  });
  assert.equal(res.status, 'resolved');
  assert.equal(res.pr.number, 77);
  assert.equal(res.source, 'commit_prs');
});

test('resolveWorkflowRunPr returns unresolved when no matching PR exists', async () => {
  const github = makeFakeGithub({ prs: {}, listed: [], commitPrs: [] });
  const res = await resolveWorkflowRunPr({
    github,
    context: makeContext({
      run: {
        id: 503,
        conclusion: 'failure',
        head_sha: 'missing',
        head_branch: 'fix',
        repository: { id: 1 },
        head_repository: { id: 200, owner: { login: 'someone' } },
        pull_requests: [],
      },
    }),
    prFile: '/nonexistent/NR',
  });
  assert.equal(res.status, 'unresolved');
  assert.equal(res.pr, null);
});

test('isTrustedReadyForReview grants exemption for genuine ready_for_review even when opened failed to label', () => {
  const basePr = {
    draft: false,
    created_at: '2026-12-03T10:00:00Z',
    labels: [{ name: 'new-contributor' }],
  };
  const run = { created_at: '2026-12-03T12:01:00Z' };

  assert.equal(
    isTrustedReadyForReview({
      events: [{ event: 'ready_for_review', created_at: '2026-12-03T12:00:30Z' }],
      pr: basePr,
      run,
    }),
    true,
  );

  // Failed earlier opened run left PR without new-contributor label; genuine ready_for_review still exempts
  assert.equal(
    isTrustedReadyForReview({
      events: [{ event: 'ready_for_review', created_at: '2026-12-03T12:00:30Z' }],
      pr: { ...basePr, labels: [] },
      run,
    }),
    true,
  );

  // Spoofed/missing ready_for_review on newly opened PR
  assert.equal(isTrustedReadyForReview({ events: [], pr: basePr, run }), false);

  // Reopened after an earlier ready_for_review
  assert.equal(
    isTrustedReadyForReview({
      events: [
        { event: 'ready_for_review', created_at: '2026-12-03T11:00:00Z' },
        { event: 'reopened', created_at: '2026-12-03T12:00:00Z' },
      ],
      pr: basePr,
      run,
    }),
    false,
  );
});

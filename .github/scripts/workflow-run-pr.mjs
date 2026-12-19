// SPDX-License-Identifier: Apache-2.0

import { existsSync, readFileSync } from 'node:fs';

/**
 * Parses a strictly positive safe integer PR number from an artifact file.
 * @param {string} [filePath='.pr/NR']
 * @returns {number|null}
 */
export function readArtifactPrNumber(filePath = '.pr/NR') {
  if (!filePath || !existsSync(filePath)) return null;
  let content;
  try {
    content = readFileSync(filePath, 'utf8').trim();
  } catch {
    return null;
  }
  if (!/^[1-9]\d*$/.test(content)) return null;
  const n = Number(content);
  return Number.isSafeInteger(n) && n >= 1 ? n : null;
}

/**
 * Returns true only when `pr` matches the triggering `workflow_run`'s trusted
 * commit SHA, head branch, and (when distinct) head repository ID.
 */
export function prMatchesWorkflowRun(pr, run) {
  if (!pr || !run || !run.head_sha) return false;
  if (pr.head?.sha !== run.head_sha) return false;
  if (run.head_branch && pr.head?.ref !== run.head_branch) return false;

  const baseRepoId = run.repository?.id;
  const runHeadRepoId = run.head_repository?.id;
  const prHeadRepoId = pr.head?.repo?.id;
  if (runHeadRepoId != null && baseRepoId != null && runHeadRepoId !== baseRepoId && prHeadRepoId != null) {
    if (prHeadRepoId !== runHeadRepoId) return false;
  }

  if (Array.isArray(run.pull_requests) && run.pull_requests.length > 0) {
    const sameRepoPrs = run.pull_requests.filter(
      (p) => p?.number && (!p.base?.repo?.id || !baseRepoId || p.base.repo.id === baseRepoId),
    );
    if (sameRepoPrs.length > 0 && !sameRepoPrs.some((p) => p.number === pr.number)) {
      return false;
    }
  }

  return true;
}

/**
 * Returns true if the triggering workflow run was skipped/cancelled rather than
 * having at least one job actually execute.
 */
export async function triggerRunWasSkipped({ github, owner, repo, run }) {
  if (!run) return true;
  if (run.conclusion === 'skipped' || run.conclusion === 'cancelled') return true;
  if (!github?.rest?.actions?.listJobsForWorkflowRun || !run.id) return false;

  const { data } = await github.rest.actions.listJobsForWorkflowRun({
    owner,
    repo,
    run_id: run.id,
    per_page: 100,
  });
  const jobs = data?.jobs ?? [];
  return jobs.length > 0 && jobs.every((j) => j.conclusion === 'skipped');
}

/**
 * Resolves and verifies the PR for a `workflow_run` event using trusted GitHub
 * API metadata. An artifact PR number is used only as a hint that must pass
 * `prMatchesWorkflowRun`; missing, expired, or mismatched artifacts fall back
 * to API discovery by commit SHA / head ref. Ambiguous fallback matches are
 * rejected instead of guessing.
 *
 * @returns {Promise<{status: 'resolved'|'skipped'|'ambiguous'|'unresolved', pr: any|null, source?: string}>}
 */
export async function resolveWorkflowRunPr({ github, context, core, prFile = '.pr/NR' }) {
  const { owner, repo } = context.repo;
  const run = context.payload.workflow_run;

  if (await triggerRunWasSkipped({ github, owner, repo, run })) {
    core?.info?.('Trigger workflow run was skipped or cancelled; skipping.');
    return { status: 'skipped', pr: null };
  }

  const fetchFullPr = async (pullNumber) => {
    try {
      const { data } = await github.rest.pulls.get({ owner, repo, pull_number: pullNumber });
      return data;
    } catch (err) {
      if (err?.status === 404) return null;
      throw err;
    }
  };

  const resolveUnique = async (candidates, source) => {
    const uniqueNumbers = [...new Set(candidates.map((c) => c?.number).filter(Boolean))];
    const verified = [];
    for (const num of uniqueNumbers) {
      const full = await fetchFullPr(num);
      if (full && prMatchesWorkflowRun(full, run)) {
        verified.push(full);
      }
    }
    if (verified.length === 1) {
      return { status: 'resolved', pr: verified[0], source };
    }
    if (verified.length > 1) {
      core?.warning?.(
        `Multiple PRs (${verified.map((p) => `#${p.number}`).join(', ')}) match workflow_run head (${run?.head_branch} / ${run?.head_sha}); refusing ambiguous match.`,
      );
      return { status: 'ambiguous', pr: null };
    }
    return null;
  };

  const artifactPr = readArtifactPrNumber(prFile);
  if (artifactPr) {
    const candidate = await fetchFullPr(artifactPr);
    if (candidate && prMatchesWorkflowRun(candidate, run)) {
      return { status: 'resolved', pr: candidate, source: 'artifact' };
    }
    core?.warning?.(
      `Artifact PR #${artifactPr} does not match workflow_run head (${run?.head_branch} / ${run?.head_sha}); ignoring artifact.`,
    );
  }

  const baseRepoId = run?.repository?.id;
  const sameRepoCandidates = (run?.pull_requests ?? []).filter(
    (p) => p?.number && (!p.base?.repo?.id || !baseRepoId || p.base.repo.id === baseRepoId),
  );
  if (sameRepoCandidates.length > 0) {
    const res = await resolveUnique(sameRepoCandidates, 'workflow_run.pull_requests');
    if (res) return res;
  }

  const headOwner = run?.head_repository?.owner?.login;
  if (headOwner && run?.head_branch && github?.rest?.pulls?.list) {
    const listed = await github.paginate(github.rest.pulls.list, {
      owner,
      repo,
      state: 'all',
      head: `${headOwner}:${run.head_branch}`,
      per_page: 100,
    });
    const matching = listed.filter((item) => prMatchesWorkflowRun(item, run));
    if (matching.length > 0) {
      const res = await resolveUnique(matching, 'pulls.list');
      if (res) return res;
    }
  }

  if (run?.head_sha && github?.rest?.repos?.listPullRequestsAssociatedWithCommit) {
    const { data: associated } = await github.rest.repos.listPullRequestsAssociatedWithCommit({
      owner,
      repo,
      commit_sha: run.head_sha,
      per_page: 100,
    });
    const matching = (associated ?? []).filter((item) => prMatchesWorkflowRun(item, run));
    if (matching.length > 0) {
      const res = await resolveUnique(matching, 'commit_prs');
      if (res) return res;
    }
  }

  return { status: 'unresolved', pr: null };
}

/**
 * Determines from trusted GitHub timeline events and live PR state whether a
 * `new-contributor-guard` run corresponds to a genuine `ready_for_review`
 * transition rather than an initial open or reopen. Does not require an
 * earlier `opened` run to have succeeded in adding `new-contributor`.
 */
export function isTrustedReadyForReview({
  events,
  pr,
  run,
  windowMs = 10 * 60 * 1000,
}) {
  if (!pr || pr.draft) return false;

  const readyEvents = (events ?? []).filter((e) => e?.event === 'ready_for_review' && e?.created_at);
  if (readyEvents.length === 0) return false;
  const latestReadyMs = Math.max(...readyEvents.map((e) => new Date(e.created_at).getTime()));

  const prCreatedMs = pr.created_at ? new Date(pr.created_at).getTime() : 0;
  if (latestReadyMs <= prCreatedMs) return false;

  const reopenedEvents = (events ?? []).filter((e) => e?.event === 'reopened' && e?.created_at);
  if (reopenedEvents.length > 0) {
    const latestReopenedMs = Math.max(...reopenedEvents.map((e) => new Date(e.created_at).getTime()));
    if (latestReadyMs <= latestReopenedMs) return false;
  }

  if (run?.created_at) {
    const runCreatedMs = new Date(run.created_at).getTime();
    if (latestReadyMs > runCreatedMs + 60_000) return false;
    if (runCreatedMs - latestReadyMs > windowMs) return false;
  }

  return true;
}

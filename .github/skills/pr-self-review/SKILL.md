---
name: pr-self-review
description: Review a Visdom branch before opening a pull request and prepare a short, evidence-based comment for the PR.
---

<!-- SPDX-License-Identifier: Apache-2.0
     https://www.apache.org/licenses/LICENSE-2.0 -->

# Review a pull request before opening it

1. Check the contributor's open PRs in the target repository against the
   [contributor guidelines](../../../CONTRIBUTING.md#pull-requests). If the queue
   is full or the change still needs work, keep working on the fork.
2. Compare the proposed head with the merge base of its target branch. Give
   independent review workers the diff and intended behavior before telling them
   your conclusions. For example, ask one to trace the changed behavior and
   another to check tests and compatibility. Use a lower-cost model for focused
   checks when available. If delegation is unavailable, do these passes yourself.
3. Verify each reported problem against the actual code. Fix confirmed issues,
   run the relevant checks, and re-review the final changes. Record the short
   commit ID, names of the tools actually used, and any checks you could not run.
4. Fill out the [PR template](../../../PULL_REQUEST_TEMPLATE.md). Follow the
   [attribution rules](../../../AGENTS.md#ai-attribution-rules) for both the
   description and the review. Keep the author line above any automated summaries.
   Recheck the open PR count immediately before opening a ready PR when authorized.
5. Confirm the PR head matches the commit you reviewed. Prepare one TL;DR with
   that commit, fixes, test results and remaining questions. When applicable,
   name the tools used for the review in the final attribution line. After each
   push, review the new diff and update the same comment with the new commit.
   Only post or edit when authorized. Otherwise give the text to the author.

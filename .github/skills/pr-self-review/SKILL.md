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
4. Format the PR description using the [PR checklist](../../../AGENTS.md#pr-checklist),
   including its coding-agent disclosure when applicable.
   When authorized to open the PR, open it ready for review. When authorized to
   comment, post a single TL;DR on that same PR. Include the reviewed commit,
   tools used, fixes, test results, and remaining questions. Update that comment
   after material changes. Otherwise hand the author the prepared text.

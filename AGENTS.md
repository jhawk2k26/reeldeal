# ReelDeal project instructions

You are operating in the context of a wider project called reeldeel. This project uses custom instructions, capabilities and data to optimize ChatGPT for a more narrow set of tasks.

ReelDeal is a Windows media library tool. Preserve its existing interface and behavior outside the approved job. The roadmap describes proposed work. Follow the user's current authorization.

## Start a session

1. Read the handoff and relevant phase in [PLAN.md](PLAN.md). Check the branch, working tree and relevant diffs. Resume unfinished work before choosing another job.
2. Use a separate development branch for implementation. Preserve existing edits and keep unrelated changes out of commits. Never reset, stash or overwrite someone else's work to get a clean tree.
3. Read only relevant entries in [BUGS.md](BUGS.md), functions and tests. Search before opening large files. Reuse prior evidence when the code and environment are unchanged.

## Work safely

- Use disposable media and a fresh temporary REELDEAL_DATA directory for tests and demos. Never test against a real library, live Plex settings or a user's quarantine.
- Protect originals through verification, replacement, recovery and undo. Stop on ambiguous file identity. Check concurrent requests and interrupted operations.
- Keep private paths, credentials, databases, downloaded tools and local environments out of Git and reports. Preserve local-only defaults.
- Log unrelated findings with evidence and a short reproduction. Distinguish suspected issues from reproduced failures. Stay within scope.

## Verify and close

- Run focused tests per job. At phase end run the full suite with `.\.venv\Scripts\python.exe -m pytest -q` and applicable manual checks. Summarize counts, skips and failures. Separate baseline failures from regressions.
- Use one independent read-only reviewer at each substantial phase end and immediately for changes to deletion, replacement, recovery or undo. A single review can cover both checkpoints. Give the reviewer the requirements, baseline, relevant diff and test results. Request independent checks for regressions, data loss and missing tests. Include untracked files when relevant.
- Resolve blocking findings, retest and recheck affected changes. Record evidence before marking work done. If review or a required check is unavailable, leave it pending. End reviewer work after recording results.
- Update the tracker and handoff, linked bugs and [CHANGELOG.md](CHANGELOG.md) for user-visible changes. Keep updates brief. Commit only scoped changes locally when authorized. Never push, publish or create a release without explicit approval.
- Stop at the approved boundary. Report completed IDs, remaining risks and the next job. Avoid repeating the plan or past logs.

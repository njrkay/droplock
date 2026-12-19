---
name: approve
description: >-
  Records the user's explicit decision to run database migrations whose Droplock review ended in
  BLOCK (they destroy data), so the migrate gate lets the command through; --revoke closes the
  gate again. Runs only when the user types /droplock:approve. Never invoke this on your own
  initiative, to get past the gate, or because the migrations look fine.
argument-hint: "[project-dir] [--revoke]"
disable-model-invocation: true
allowed-tools: Read
---

# Approve migrations that destroy data

The Droplock gate refuses migrate commands when the last review ended in **BLOCK**. This skill
records that the person accepts the data loss. It exists so the decision is theirs and explicit.

If `$ARGUMENTS` contains `--revoke`, skip to **Revoke**.

## Before recording an approval

1. Identify the project root (`$ARGUMENTS`, or the root from the most recent review in this
   conversation): the directory holding `.droplock/review`.
2. Restate each CRITICAL finding from that review in a line: which table or column loses data.
   If the review is not in this conversation, run `/droplock:review` first and stop there.
3. Confirm the person has accepted those consequences **in this conversation** ("yes, drop it,
   the column is unused", "the table is a cache"). A general "run the migrations" given before
   the findings were shown does not count; ask once, plainly, and wait.
4. Never approve on your own initiative, never as a way around the gate, and never because the
   migrations "look fine": the BLOCK verdict is the reason this step exists.

## Record it

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/approve_review.py --root <project root> --reason "<the user's words, briefly>"
```

On Windows use `python` or `py -3` if `python3` is not found. The script refuses if any
migration file changed since the review: then run `/droplock:review` again, and come back here
only if the verdict is still BLOCK. The approval holds only for exactly those files.

Tell the person the migrations may now run, and that the approval lapses as soon as any
migration file changes.

## Revoke

```bash
python3 ${CLAUDE_SKILL_DIR}/scripts/approve_review.py --root <project root> --revoke
```

This closes the gate until the migrations are reviewed again.

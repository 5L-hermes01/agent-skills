---
name: reading-queue
description: "Park links to read later, then pull and summarize them."
version: 1.0.0
author: Hermes Agent 01
license: MIT
metadata:
  hermes:
    tags: [reading, links, queue, triage, research, pull-later]
    related_skills: [structured-digest, grounded-citations]
---

# Reading queue (pull later)

When the user says "add this to my reading list / pull later / save these links",
file them in the queue. When they say "pull #3" or "pull the queue", fetch, read
and summarize from it — then mark the item done.

## When to Use

- "add these links to pull later" / "save this for me to read" / "put it on my reading list"
- "pull #3" / "what's next in the queue" / "summarize what I parked"
- Anything where the user hands over a URL or document name without wanting it read right now.

## Where it lives

- Queue: `/opt/data/references/` + `reading-queue.json` — durable; the nightly sync
  only rewrites `skills/`, so this never gets wiped.
- CLI: `/opt/data/scripts/reading-queue.py` (stdlib only)

```bash
python3 /opt/data/scripts/reading-queue.py list              # pending
python3 /opt/data/scripts/reading-queue.py list --status all
python3 /opt/data/scripts/reading-queue.py next              # oldest pending
python3 /opt/data/scripts/reading-queue.py add URL --title "…" --kind article --notes "…"
python3 /opt/data/scripts/reading-queue.py show 6            # full record as JSON
python3 /opt/data/scripts/reading-queue.py done 6 --note "read: …"
```

Adding is idempotent — re-adding an existing URL prints `already queued` and
changes nothing. Writes are atomic (tmp + rename), so an interrupted add cannot
truncate the queue.

## Filing rules

1. **Copy URLs verbatim.** Do not fix typos, strip trailing `?`, or normalize
   casing — the link as given is the link the user meant (a repo named
   `recurrent-looped-tranformer` stays misspelled).
2. Give each entry a real title and a `kind` (`article`, `blog`, `paper`,
   `preprint`, `tool`, `image`, `link`) plus a one-line note when the entry only
   makes sense in context (e.g. "figure from repo X; pair with #2").
3. **No URL means no pull.** If the user names a document without a link (a
   filename or title), file it with `"url": null` and say so in `notes`. Never
   attach a guessed URL — a wrong link is worse than an empty one.

## Pulling an item

1. `show <id>` for the record; `next` if the request was vague.
2. Fetch: `web_extract` for articles and blogs; `web_extract` on the PDF URL for
   papers; for images, `vision_analyze` (a repo/blob URL needs the raw URL —
   `raw.githubusercontent.com/<owner>/<repo>/<branch>/<path>`).
3. Summarize for the deliverable the user wants (Signal: plain text, phone-width;
   a paper: problem → method → result → why it matters). Cite the URL for every
   claim; if a fetch fails, report the failure instead of summarizing from the
   title.
4. `done <id> --note "<one line: what it was actually about>"` — the queue is
   for motion, not storage.

## Pitfalls

- A GitHub `blob/` URL returns HTML, not the image; convert to `raw.githubusercontent.com`.
- Paywalled or bot-walled pages: use `blocked-page-recovery` rather than
  guessing content.
- Don't bulk-summarize the whole queue into one blob unless asked — one item at a
  time, marked done as it goes.

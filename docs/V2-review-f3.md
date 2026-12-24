# Review of F3, proof from the file (GPT Sol, 2026-12-25)

The orchestrator sends this to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder fixing the findings of the second-model review of F3 in Online Scout, a local-first web agent in Python. F3 covers `scout/proof.py`, `record_proof` in `scout/library.py`, and `filecheck.file_text`.

- **Reviewed:** range `83469b8..779d466`, merged in `0f765a0`, by GPT Sol at high effort.
- **Brief:** [V2-brief-f.md](V2-brief-f.md), the F3 part.
- The reviewer reproduced every finding with generated local files. Fix each one, with a test that fails before your fix and passes after it.
- If you judge a finding wrong, say why in your report and leave it unfixed.
- Do the work yourself and start no subagents.

## Findings

1. **High: writing the proof can delete the verified file** (`scout/library.py`, about line 337).
   - What happens: a text download named `20261224-field-notes.md.tmp`, saved as "Field Notes", reported success, but the file was gone while the index and the front matter still pointed to it. `record_proof` used the file's own path as its temporary Markdown file, then moved it over the item's Markdown.
   - Fix: a temporary file made uniquely (`tempfile` in the item's folder), removed if the write fails.
2. **High: a proof flag can carry a credential past the scrubber** (`scout/proof.py`, about line 327).
   - What happens: a file echoed a test password containing both kinds of quote. The saved proof title was redacted, but the mismatch flag kept a reversible Python-escaped copy, in the front matter and in the scrubbed tool result. `check_title` applies `repr` before the scrubber sees the text, and the scrubber misses Python's escaped apostrophe.
   - Fix: scrub the raw excerpts before formatting any diagnostic, never `repr` a page's text into a flag, and cover this path in `test_every_secret_used_is_scrubbed_from_everything_recorded_or_shown` (`tests/test_v2_s3.py`). Consider whether `scout/redact.py` should also match a Python-escaped form; one mixture more is cheap.
3. **High: a multi-line PDF metadata title can confirm a wrong edition, or a blank scan** (`scout/proof.py`, about line 261; `scout/filecheck.py`, about line 273).
   - What happens: an eighth-edition PDF whose metadata title gave the ninth edition and its ISBN got `high` confidence with all three checks confirmed. A blank PDF carrying the same metadata did too. The reader strips one line from a combined metadata-and-page string, so multi-line metadata survives as page evidence. Separately, with a single-line title, Q6 accepted the ninth edition while F3 flagged the eighth.
   - Fix: the shared reader returns the metadata and the page text separately, and both edition checks (F3's and Q6's) read the page text only.
4. **Medium: a book can confirm another edition and ISBN that it advertises** (`scout/proof.py`, about lines 342 and 356).
   - What happens: a file identifying itself as the eighth edition, with its own ISBN, also had a line advertising the ninth edition and its ISBN. Asking for the ninth gave `high`, with no flag.
   - Fix: keep each match's context, prefer the file's self-identification (the copyright and title pages, "this edition", the imprint line), and treat an unresolved conflict as unconfirmed with a flag.
5. **Medium: an invalid ISBN-13 can confirm another ISBN** (`scout/proof.py`, about line 209).
   - What happens: `ISBN-13: 9780000003000` fails its checksum. The parser retried its first ten digits as an ISBN-10, converted them to `9789780000004`, and confirmed that ISBN.
   - Fix: check the whole token against its stated length and checksum; never retry a prefix.
6. **Medium: cited identifiers can establish a paper's identity** (`scout/proof.py`, about lines 289 and 374).
   - What happens: a paper declared its own DOI and cited another DOI and an arXiv id in a sentence. Asking for the cited ones confirmed both and raised confidence to `high`.
   - Fix: an identifier counts only with evidence that it belongs to the document (the title block, the first page's header or footer, the metadata), never from running text or the references.
7. **Medium: the parsers' limits leave expensive work outside them** (`scout/tools/web.py`, about line 263; `scout/proof.py`, about line 107; `scout/resilience.py`, about line 315).
   - What happens:
     - a six-page PDF gave 599,999 characters to the proof;
     - an EPUB's 5,001 central-directory entries were all built before the 5,000-entry guard ran;
     - a save with a slow reader returned a tool timeout after filing, and the worker went on writing the proof afterwards.
   - Fix: check the archive directory's size before loading its entries, cap the text read, and make sure a proof finished after its tool timed out is either written correctly (the item is filed: its proof is welcome) or dropped. Say which in your report.
8. **Medium: a proof that failed once stays missing after a successful retry** (`scout/agent.py`, about line 787).
   - What happens: one proof error was injected after filing. The same save, repeated with the reader restored, said the item was already in the library, and its front matter still had no `proof`.
   - Fix: when deduplication finds the same verified file (by sha256) and the same citation, and the item has no proof, write it.
9. **Medium: an EPUB's title can be flagged wrong though its package metadata matches** (`scout/proof.py`, about lines 267 and 319).
   - What happens: an EPUB with an image-only cover and a text copyright page declared `Campbell Biology` in its package. The proof recorded that exact title, but marked the title `disagrees` with `low` confidence.
   - Fix: use the package title as title evidence, and handle a conflicting title page explicitly.
10. **Medium: a host name prefix can raise confidence** (`scout/proof.py`, about lines 447 and 494).
    - What happens: the same title-only PDF got `medium` from `website.example` and `high` from `repository.website.example`, with `shadow-library` declared both times. The generic host pattern sets a trusted class before the declaration is read.
    - Fix: trust only named domains and the person's configured hosts. Host-name patterns are hints that never make a class trusted, and a declaration of an untrusted class is never overridden upward.
11. **Low: attaching a file drops the asked edition and ISBN from the top level** (`scout/library.py`, about line 214).
    - What happens: a citation saved first, then its verified file attached with `edition` and `isbn`. Both reached `proof.asked` but not the top-level front matter.
    - Fix: carry the citation's fields through the attachment.

Improvements:
- Make `test_nothing_site_specific_for_shadow_libraries_ships` check the rule repository-wide, not only the `shadow-library` row.
- Keep a paired test that varies `source_label` with the same file and citation.

## Hard rules

- Work only in your own checkout. No push, no PR.
- No new Python dependency. Tests offline.
- The library's front-matter contract stays stable for existing fields (rule 11).
- Nothing reaches the library unverified.
- Commit early: a WIP commit after each finding or two.

## When you are done

- The full suite passes: `SCOUT_TEST_SLOW=2 .venv/bin/python -m pytest -q`, or `/Users/gandalf/Documents/online-scout/.venv/bin/python` if your worktree has no `.venv`.
- AGENTS.md's `scout/proof.py` and `scout/library.py` rows are updated where the behaviour changed.
- Report: the branch, the last commit, the test count, and one line per finding.

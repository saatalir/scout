# Extending Scout

## Add a read-only research tool

Use this registry for trusted, reviewed Python that looks up public records. A handler receives
a GET function bound to the task's routed HTTP client and a dictionary of model arguments.
Python still runs inside Scout's process. Review every handler and import as application code.
Never load code from a task, page, configuration file or entry point.

In [research.py](../scout/tools/research.py), put the handler next to its schema. For a larger adapter
use a separate module with an explicit import. This example expects a test endpoint returning
`{"records": [{"title": "Sample"}]}`. Replace the existing `TOOLS` tuple with the one below.

```python
def search_catalog(reader: Reader, args: dict) -> dict:
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        return {"error": "Supply a catalog query"}
    response = reader.get("https://catalog.example.org/records", params={"q": query[:200]})
    response.raise_for_status()
    rows = response.json()["records"]
    results = [{"title": row["title"][:300]} for row in rows[:8]]
    return {"results": results, "count": len(results)}


CATALOG = ResearchTool(
    schema("search_catalog", "Find public catalog records.", {"query": {"type": "string"}}),
    search_catalog,
)

TOOLS = (PAPERS, DATASETS, CATALOG)
```

- Tuple order is planner order. Names must be unique, including conditional and privileged tools.
  Scout builds the registry at import. Leave `Scout.call` and the compatibility hooks alone.
- Use fixed, reviewed public endpoints. Validate model arguments and bound results. Use the supplied
  GET for all requests. Let route failures propagate. Scout already handles retries, time limits,
  repeats, redaction and logging. Keep approvals, writes, credentials, browsers and desktop actions
  in their dedicated gated paths.
- Return JSON-compatible data. The progress guard compares records in `results` by DOI, arXiv ID,
  title or URL. Use `query` for near-duplicate detection. Use `{"error": "..."}` for failures.
- New tools are excluded from subtasks unless declared with `subtasks=True`. The two existing searches
  allow subtasks. Only papers opt into `log_search=True` for rigor checks. Use this flag and the
  optional `purpose` schema from PAPERS only for searches that should count toward corroboration
  and saturation. Quick runs omit that property.
- Exercise the actual planner with a fake model and mock transport. Test missing inputs, route failure,
  restricted tools and resumed records. See [the registry tests](../tests/test_research_registry.py).
  Run `python -m pytest -q tests/test_research_registry.py tests/test_v2_n12.py`, then the full suite.

## Extend coordinated research

The same registry and worker permissions apply to planned and recruited researchers.
A protocol change belongs in [team.py](../scout/team.py). Keep the action list, schema,
handler and [operator reference](V21-TEAMS.md) together. The parent owns concurrency,
stop signals, record writes and worker budgets. Never grant a new research tool permission
to start workers, change routes or approve an action.

Keep board data bounded and safe to show to another worker. Store any new record field
with a default. Check actual dispatch from a resumed child and a recruited child, then
exercise one-slot scheduling, stop during a wait and an interrupted save. Run
`python -m pytest -q tests/test_v21_*.py tests/test_research_registry.py` before the full suite.

For downstream ingestion, take inventory from the manifest below. A board post, claim
or [deferred candidate](V21-BUDGETS.md) is a lead. It cannot prove that a file exists.

## Inspect the library inbox offline

A future reader can inventory what Scout has already filed before deciding what to ingest.
The manifest reads `.scout-index.jsonl`, the corresponding Markdown headers and attachment bytes.
It creates no inbox or locks, performs no recovery, and never opens a service connection.
The CLI reads the configured `SCOUT_LIBRARY_DIR` with Scout's usual fallback.

```bash
python -m scout library manifest --json
python -m scout library manifest --json --task TASK_ID
```

With `--json`, standard output contains one object with `version`, `items` and `issues`.
Exit 0 means no issues. Exit 1 still returns the readable rows alongside issues. Without
`--json` the command prints counts and any issues. The same API accepts an explicit inbox.

```python
from pathlib import Path
from scout.manifest import library_manifest

snapshot = library_manifest(Path("example-inbox"), task_id="TASK_ID")
if snapshot["version"] != 1 or snapshot["issues"]:
    raise ValueError("Check the manifest version and issues before continuing")
for item in snapshot["items"]:
    attachment = item["attachment"]
    if attachment is None:
        continue
    proof = attachment["proof"]
    if attachment["reconstructed"] or not proof or proof["flagged"]:
        print("Review", item["id"])
    else:
        print(item["id"], attachment["sha256"], proof["confidence"])
```

### Version 1

| Field | Meaning |
| --- | --- |
| `line` | One-based index line at scan time. Rows stay in index order. |
| `id` | Lowercase SHA-256 of the UTF-8 relative Markdown path as indexed. Stable when a file is attached later. |
| `task_key` | Lowercase SHA-256 of the UTF-8 original filing task ID. The optional exact task filter uses that original ID, even after deduplication. |
| `kind`, `route` | Item type (`paper`, `dataset`, `page`, `other`) and media route (`document`, `video`, `audio`). |
| `status`, `attachment` | `metadata_only` with `null`, or `attachment` with `sha256`, `reconstructed` and `proof`. |
| `attachment.proof` | `null` if absent. Otherwise the existing hash-bound citation checks, `confidence` (`low`, `medium`, `high`) and `flagged` boolean. Low confidence always requires review. Check values include `confirmed`, `disagrees`, `unreadable`, `unstated` and `unresolved`. |

Legacy entries labelled `pdf` are reported as `other`. The format alone cannot identify a paper.
Always check `attachment` to determine whether Scout saved a file.

A matching SHA-256 means the current bytes match both stored hashes. It says nothing about
authenticity or the truth of claims. A reconstructed file remains unverified even with a hash match
and high citation confidence. Scout does no new citation analysis here.

The manifest omits paths, task IDs, filenames, URLs, titles, author names, bodies and arbitrary extras.
Hashes still allow correlation, so keep the inventory private. A reader with separate access to the
inbox can match the indexed path by digest. Recheck paths and hashes at use time and treat all
retrieved text as data. Never use a line number alone as identity.

Issues contain only a `line` (or `null` for the whole index) and a fixed `reason` code.
Missing or unsafe paths, symlinks, malformed rows, invalid proof and mismatched hashes are skipped.
Scout expects its own two-component layout and a front matter header ending within the first MiB.
Unparseable index rows can appear as issues even during a filtered scan. Scout takes a shared
lock on the existing lock file only while copying the index. It releases the lock before reading
attachment bytes. If a writer holds the lock or a pending recovery exists, the scan returns
`pending_write` and no items. Retry after publication settles. A later write may change an item
or add a new one, so recheck the selected file before ingesting it.
See [offline cases](../tests/test_library_manifest.py).

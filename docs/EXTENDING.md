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

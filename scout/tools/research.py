"""Tier 1 research tools. Add reviewed definitions to TOOLS below, in planner order."""

from __future__ import annotations

from typing import Any

from .. import routes as routing
from ..library import find_existing
from . import academic
from .registry import Reader, ResearchTool, schema

PAPER_FALLBACK = ("openalex", "crossref", "semantic_scholar", "arxiv")   # pubmed only when asked: biomedicine
PURPOSE = {"type": "string", "enum": ["main", "counter"], "description": "counter: this search looks for disagreement, criticism, failed replications or newer data contradicting what you found (default main)."}


def search_papers(client: Reader, a: dict, *, existing=find_existing, fallback=PAPER_FALLBACK) -> dict:
    wanted = a.get("source", "openalex")
    order = [wanted] if a.get("arxiv_id") else [wanted] + [s for s in fallback if s != wanted]
    tried, papers, used = [], [], wanted
    for src in order:
        try:
            papers = academic.search_papers(client, a["query"], src, year_from=a.get("year_from"),
                                            max_results=max(1, min(int(a.get("max_results") or 8), 25)),
                                            sort=a.get("sort") or "relevance", arxiv_id=a.get("arxiv_id"))
        except routing.RouteUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 - try the next source (R2)
            tried.append(f"{src}: {type(e).__name__}: {str(e)[:120]}")
            continue
        used = src
        if papers:
            break
        tried.append(f"{src}: no results")
    out = []
    for p in papers:
        d = p.to_dict()
        if existing(doi=p.doi, arxiv=p.arxiv, url=p.url):
            d["already_in_library"] = True
        out.append(d)
    res: dict[str, Any] = {"source": used, "count": len(out), "results": out}
    if tried:
        res["fallback"] = ("Tried before this: " + "; ".join(tried)) if out else ("All sources failed or were empty: " + "; ".join(tried))
        if not out:
            res["error"] = "no results from any source"
    return res


PAPERS = ResearchTool(
    schema("search_papers",
          "Tier 1. Search an academic index. Use first for papers and their metadata. Results include doi, arxiv id, "
          "year, cited_by and pdf_url (open-access PDF) when known.",
          {"query": {"type": "string", "description": "Search terms in English."},
           "source": {"type": "string", "enum": list(academic.SOURCES),
                      "description": "openalex: broad, citation counts; arxiv: preprints (use arxiv_id for a known paper); "
                                     "crossref: DOIs and publisher metadata; semantic_scholar: broad, open-access PDFs "
                                     "(often rate-limited); pubmed: biomedicine only."},
           "year_from": {"type": "integer", "description": "Earliest publication year, inclusive."},
           "max_results": {"type": "integer", "description": "1-25 (default 8)."},
           "sort": {"type": "string", "enum": ["relevance", "cited"], "description": "openalex only."},
           "arxiv_id": {"type": "string", "description": "arxiv only: fetch this exact paper, e.g. 1706.03762."},
           "purpose": PURPOSE},
          ["query", "source"]),
    search_papers, subtasks=True, log_search=True,
)


def search_datasets(client: Reader, a: dict, *, existing=find_existing) -> dict:
    from . import datasets
    wanted = a.get("source") or "zenodo"
    order = [wanted] + (["zenodo"] if wanted != "zenodo" else [])     # R2: a portal failing -> Zenodo
    tried, found, used = [], [], wanted
    for src in order:
        try:
            found = datasets.search_datasets(client, a["query"], src, year_from=a.get("year_from"),
                                             max_results=max(1, min(int(a.get("max_results") or 8), 20)))
        except routing.RouteUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            tried.append(f"{src}: {type(e).__name__}: {str(e)[:120]}")
            continue
        used = src
        if found:
            break
        tried.append(f"{src}: no results")
    out = []
    for d in found:
        item = d.to_dict()
        item["files"] = item.get("files", [])[:8]
        if existing(doi=d.doi, url=d.url):
            item["already_in_library"] = True
        out.append(item)
    res: dict[str, Any] = {"source": used, "count": len(out), "results": out}
    if tried:
        res["fallback"] = "; ".join(tried)
        if not out:
            res["error"] = "no datasets from any source"
    return res


DATASETS = ResearchTool(
    schema("search_datasets",
          "Tier 1. Find datasets (with downloadable files) in Zenodo or national open-data portals.",
          {"query": {"type": "string"},
           "source": {"type": "string", "enum": ["zenodo", "canada", "ireland", "switzerland"],
                      "description": "zenodo: research datasets worldwide (default); the others: government open data."},
           "year_from": {"type": "integer", "description": "zenodo only."},
           "max_results": {"type": "integer", "description": "1-20 (default 8)."}},
          ["query"]),
    search_datasets, subtasks=True,
)


TOOLS = (PAPERS, DATASETS)

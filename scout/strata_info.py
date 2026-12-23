"""X4: which Strata the results were measured on, and whether it changed since the last gate.

Strata runs on another machine, so its engine version is not visible over HTTP. What is visible identifies
what matters for results: the loaded model, its context, the parallel slots, the default sampling settings and
the chat template (`/props`, `/health`). A fingerprint of those, plus `STRATA_VERSION` from `.env` when the user
copies it from `strata --version`, is recorded with every eval result. `evals/strata_pin.json` holds the
fingerprint of the passed gates, one entry per model measured (V2 N10: `latest` names the last one); the startup
check, `scout doctor` and `scripts/check_connection.py` say when the server no longer matches it, as a note: it is
never a gate, Scout runs whatever model the engine serves (scout/models.py).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .config import ROOT

PIN = ROOT / "evals" / "strata_pin.json"
FIELDS = ("model", "n_ctx", "slots", "sampling", "template_sha256", "service", "version")


def fingerprint(base_url: str, api_key: str | None, *, get: Any = None) -> dict:
    """What identifies the running Strata, from /props and /health (no secrets, no hostnames)."""
    import httpx
    get = get or (lambda url, **kw: httpx.get(url, timeout=10, **kw))
    root = base_url.rstrip("/").removesuffix("/v1")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    props = get(root + "/props", headers=headers).json()
    health = get(root + "/health", headers=headers).json()
    gen = props.get("default_generation_settings") or {}
    template = props.get("chat_template") or ""
    return {"model": props.get("model_alias") or health.get("model"),
            "n_ctx": gen.get("n_ctx") or health.get("max_context"),
            "slots": props.get("total_slots"),
            "sampling": gen.get("params") or {},
            "template_sha256": hashlib.sha256(template.encode("utf-8")).hexdigest() if template else None,
            "service": health.get("service"),
            "version": os.getenv("STRATA_VERSION") or None}


def fingerprint_id(fp: dict) -> str:
    """A short id of a fingerprint, for result tables."""
    return hashlib.sha256(json.dumps({k: fp.get(k) for k in FIELDS}, sort_keys=True).encode()).hexdigest()[:12]


def current(settings: Any = None, *, get: Any = None) -> dict:
    from .config import load_settings
    s = settings or load_settings()
    return fingerprint(s.base_url, s.api_key, get=get)


def _pin_path(path: Path | None) -> Path:
    return PIN if path is None else Path(path)


def load_pins(path: Path | None = None) -> dict[str, dict]:
    """V2 N10: every pin, by the model id a gate was measured on: {model: {"gate", "id", "fingerprint"}}. The file
    keeps one entry per model (`models`) and names the latest (`latest`); an older file (one pin) reads as its one
    model's. {} when there is none."""
    try:
        raw = json.loads(_pin_path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("models"), dict):
        return {k: v for k, v in raw["models"].items() if isinstance(k, str) and isinstance(v, dict)}
    model = (raw.get("fingerprint") or {}).get("model")
    return {model: raw} if isinstance(model, str) and model else {}


def latest_model(path: Path | None = None) -> str | None:
    """The model the last passed gate was measured on."""
    try:
        raw = json.loads(_pin_path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(raw, dict) and isinstance(raw.get("latest"), str):
        return raw["latest"]
    pins = load_pins(path)
    return next(iter(pins), None)


def measured_models(path: Path | None = None) -> list[str]:
    """The models passed gates were measured on, the latest first (models.PICK_RULES' "measured")."""
    pins = load_pins(path)
    first = latest_model(path)
    return ([first] if first in pins else []) + [m for m in pins if m != first]


def pin_for(model: str | None, path: Path | None = None) -> dict | None:
    """The pin of the gates measured on `model`, if any."""
    return load_pins(path).get(model) if model else None


def load_pin(path: Path | None = None) -> dict | None:
    """The latest pin (the shape one pin has: gate, id, fingerprint), or None."""
    pins = load_pins(path)
    first = latest_model(path)
    return pins.get(first) if first else None


def save_pin(fp: dict, gate: str, path: Path | None = None, *, model: str | None = None) -> None:
    """Record the fingerprint a gate passed on (the file is committed: it names no machine), under the model the
    gate measured (`model`, the id the run sent; default: the fingerprint's model). The pins of other models are
    kept, so switching back to a measured model finds its results; this one becomes the latest."""
    p = _pin_path(path)
    model = model or fp.get("model") or "unknown"
    pins = load_pins(p)
    pins[model] = {"gate": gate, "id": fingerprint_id(fp), "fingerprint": {k: fp.get(k) for k in FIELDS}}
    data = {"latest": model, "models": pins}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    tmp.replace(p)


def measured_note(running: str | None, path: Path | None = None) -> tuple[bool, str]:
    """(whether the running model was measured, one sentence): "measured on X, running Y" when it was not. Never a
    gate: a note for the person."""
    if not running:
        return False, ""
    own = pin_for(running, path)
    if own:
        return True, f"the gates were measured on {running} ({own.get('gate') or 'evals/strata_pin.json'})"
    latest = latest_model(path)
    if not latest:
        return False, f"no gate has been measured on {running} yet (evals/strata_pin.json is empty)"
    gate = (pin_for(latest, path) or {}).get("gate") or "evals/strata_pin.json"
    return False, (f"measured on {latest} ({gate}), running {running}: results on {running} are not measured; "
                   "`python -m evals.run --repeats 3` and the task gates measure it (a passed gate pins it)")


def differences(fp: dict, pin: dict | None) -> list[str]:
    """Which fields differ from the pin ([] when it matches; a missing pin is one difference). A version the
    pin did not record is not a difference (the user may add STRATA_VERSION later)."""
    if not pin:
        return ["no pin yet (evals/strata_pin.json): the next passed gate writes it"]
    old = pin.get("fingerprint") or {}
    out = []
    for k in FIELDS:
        if k == "version" and not old.get(k):
            continue
        if fp.get(k) != old.get(k):
            out.append(k if k == "template_sha256" else f"{k}: {old.get(k)!r} -> {fp.get(k)!r}")
    return out

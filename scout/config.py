"""Settings loaded from the environment (and .env)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .budgets import setting as max_tokens_setting
from .vision_coords import CONVENTIONS as VISION_CONVENTIONS, DEFAULT as VISION_COORDS_DEFAULT

ROLES = ("planner", "browser", "vision", "extractor")

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Settings:
    strata_base_url: str
    strata_api_key: str
    strata_model: str
    router: str  # "direct" | "litellm"
    litellm_base_url: str
    litellm_api_key: str
    request_timeout: float
    vision_coords: str = VISION_COORDS_DEFAULT  # how the vision role gives positions (scout/vision_coords.py)
    max_tokens: int | None = None               # SCOUT_MAX_TOKENS: None = the model's own maximum (scout/budgets.py)

    @property
    def base_url(self) -> str:
        return self.litellm_base_url if self.router == "litellm" else self.strata_base_url

    @property
    def api_key(self) -> str:
        return self.litellm_api_key if self.router == "litellm" else self.strata_api_key


def vision_coords_setting(value: str | None = None) -> str:
    """`SCOUT_VISION_COORDS` (or `value`): a name from `scout.vision_coords.CONVENTIONS`; empty = the default."""
    raw = os.getenv("SCOUT_VISION_COORDS", "") if value is None else value
    name = raw.strip().lower() or VISION_COORDS_DEFAULT
    if name not in VISION_CONVENTIONS:
        allowed = " or ".join(repr(n) for n in VISION_CONVENTIONS)
        raise ValueError(f"SCOUT_VISION_COORDS must be {allowed}, got {raw!r}")
    return name


HOME_DEFAULT = "~/.online-scout"     # SCOUT_HOME: Scout's own folder for personal files (V2 S2, S1)


class HomeError(RuntimeError):
    pass


def outside_repository(path: Path, what: str) -> Path:
    """Personal files (the vault, the site profiles and their browser data) never live inside the repository
    (AGENTS.md rule 7). Returns the path, resolved."""
    p = Path(path).expanduser().resolve()
    if p == ROOT.resolve() or ROOT.resolve() in p.parents:
        raise HomeError(f"{what} ({p}) is inside the repository: personal files must live outside it. "
                        "Set SCOUT_HOME (or the variable that names it) to a folder outside the checkout.")
    return p


def scout_home(create: bool = True) -> Path:
    """V2 S2: Scout's own folder for personal files that must never be in the repository: the vault and the site
    profiles (with a local site profile's browser data). `SCOUT_HOME`, default ~/.online-scout, created with mode
    0700. Under pytest an unset SCOUT_HOME is an error, so a test can never reach the user's own folder (the
    suite's conftest sets it to a temporary folder). Under pytest .env is not read here either, so a developer's
    .env can never point a test at real files."""
    testing = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    if not testing:
        load_dotenv(ROOT / ".env", override=False)
    raw = os.getenv("SCOUT_HOME", "").strip()
    if not raw and testing:
        raise HomeError("SCOUT_HOME is not set in a test: tests must never reach the user's own folder "
                        "(tests/conftest.py sets it to a temporary folder)")
    path = outside_repository(Path(raw or HOME_DEFAULT), "SCOUT_HOME")
    if create and not path.exists():
        path.mkdir(parents=True, mode=0o700, exist_ok=True)   # two threads at once (V2 N8: the engine's file)
        os.chmod(path, 0o700)                     # mkdir's mode is masked by the umask
    return path


def load_settings(env_file: str | os.PathLike | None = None) -> Settings:
    load_dotenv(env_file or ROOT / ".env", override=False)
    router = os.getenv("SCOUT_ROUTER", "direct").strip().lower()
    if router not in ("direct", "litellm"):
        raise ValueError(f"SCOUT_ROUTER must be 'direct' or 'litellm', got {router!r}")
    return Settings(
        strata_base_url=os.getenv("STRATA_BASE_URL", "http://strata-box:8080/v1").rstrip("/"),
        strata_api_key=os.getenv("STRATA_API_KEY", "none") or "none",
        strata_model=os.getenv("STRATA_MODEL", "auto"),
        router=router,
        litellm_base_url=os.getenv("LITELLM_BASE_URL", "http://127.0.0.1:4000/v1").rstrip("/"),
        litellm_api_key=os.getenv("LITELLM_API_KEY", "sk-scout-local"),
        request_timeout=float(os.getenv("SCOUT_REQUEST_TIMEOUT", "300")),
        vision_coords=vision_coords_setting(),
        max_tokens=max_tokens_setting(),
    )

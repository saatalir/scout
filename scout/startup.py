"""Q1: the startup check. Before the first step of `run` or `resume`, the model server must answer and list the
model Scout is configured to use, so a wrong `.env` fails at once with its fix instead of after a task record
was made and the first model turn timed out.

    problem = model_server_problem()      # None when the server is fine, else the cause and the fix

The CLI calls it through `scout.cli.startup_check`, which tests (and any caller that has its own model, such as
the eval runner, which builds `Scout` directly) can replace. The key is never printed.
"""

from __future__ import annotations

from typing import Any

from .config import Settings, load_settings

CHECK_SECONDS = 20.0       # a server that does not list its models within this is not ready for a task


# Settings whose errors name them (scout/config.py); a float() error names nothing and is the request timeout.
# A new checked setting is one entry here.
SETTING_VARIABLES = ("SCOUT_ROUTER", "SCOUT_VISION_COORDS")


def _without_keys(text: str, settings: Settings) -> str:
    """The text with every configured key removed ("none" is the placeholder for a server that wants no key). The
    longest key goes first, so a key that begins another cannot leave the rest of the longer one in view."""
    for key in sorted({settings.strata_api_key, settings.litellm_api_key} - {None, ""}, key=len, reverse=True):
        if key and key.lower() != "none" and len(key) >= 4:
            text = text.replace(key, "[key removed]")
    return text


def model_server_problem(settings: Settings | None = None, *, timeout: float = CHECK_SECONDS,
                         http_client: Any = None) -> str | None:
    """None when the model server answers and lists the configured model; otherwise one message with the cause
    and the fix (which `.env` variable, which URL was tried). Respects SCOUT_ROUTER: through LiteLLM the proxy
    must list the role `planner` (Scout's main loop asks for it); directly, Strata must list STRATA_MODEL, or
    only answer when STRATA_MODEL=auto."""
    try:
        settings = settings or load_settings()
    except ValueError as e:                                 # a bad value in .env: name the variable it came from
        var = next((v for v in SETTING_VARIABLES if v in str(e)), "SCOUT_REQUEST_TIMEOUT (a number of seconds)")
        return f"the settings could not be read: {e}. Fix {var} in .env."
    from openai import OpenAI
    url = f"{settings.base_url}/models"
    litellm = settings.router == "litellm"
    url_var = "LITELLM_BASE_URL" if litellm else "STRATA_BASE_URL"
    key_var = "LITELLM_API_KEY" if litellm else "STRATA_API_KEY"
    what = "the LiteLLM proxy" if litellm else "the model server (Strata)"
    client = None
    try:
        client = OpenAI(base_url=settings.base_url, api_key=settings.api_key, timeout=timeout, max_retries=0,
                        **({"http_client": http_client} if http_client is not None else {}))
        models = [m.id for m in client.models.list().data]
    except Exception as e:  # noqa: BLE001 - every failure is reported with its fix
        import openai
        # a server may echo the key it refused: the configured keys are taken out before anything is cut or shown
        text = _without_keys(str(e), settings)
        cause = f"{type(e).__name__}: {text.splitlines()[0][:160] if text else ''}".rstrip(": ")
        if isinstance(e, openai.AuthenticationError | openai.PermissionDeniedError):
            fix = f"check {key_var} in .env (the server refused the key)"
        elif isinstance(e, openai.APITimeoutError):
            fix = (f"the server did not answer within {timeout:.0f}s: check that it is running and that {url_var} "
                   "in .env points at it")
        else:
            fix = f"check that {what} is running and that {url_var} in .env points at it"
        return f"{what} did not answer at {url} ({cause}). Fix: {fix}."
    finally:
        if client is not None and http_client is None:      # our own connection pool: not kept for the whole run
            client.close()
    if litellm:
        if "planner" not in models:
            return (f"the LiteLLM proxy at {url} does not list the role 'planner' (it lists: "
                    f"{', '.join(models[:8]) or 'nothing'}). Fix: render and load config/litellm.template.yaml, "
                    "or set SCOUT_ROUTER=direct in .env.")
        return None
    wanted = settings.strata_model
    if not wanted or wanted == "auto":
        if not models:
            return f"the model server at {url} lists no models. Fix: load a model in Strata, or check {url_var} in .env."
        return None
    if wanted not in models:
        return (f"the model server at {url} does not list STRATA_MODEL={wanted!r} (it lists: "
                f"{', '.join(models[:8]) or 'nothing'}). Fix: set STRATA_MODEL in .env to a listed model, or load "
                f"{wanted!r} in Strata.")
    return None

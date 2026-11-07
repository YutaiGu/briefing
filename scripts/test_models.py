"""
Release gate: call every model in the panel's dropdown (MODEL_OPTIONS) once,
the same way the pipeline does (router + temperature / presence_penalty /
max_tokens), and fail if any model can't answer.

Per model it reports:
    FAIL     no usable answer (deprecated, unknown name, auth, ...)
    dropped  params the endpoint rejected; the router drops them and retries
    no price model missing from the litellm price table: cost shows 0 and the
             chunk/output budgets fall back to 8192 / 4096 tokens

Keys: <PROVIDER>_API_KEY env vars (OPENAI_API_KEY, ...) win, else the PROVIDERS
saved in config.json (repo data/ when run from source, else the installed app's).

Run (in the conda env):
    python scripts/test_models.py                      # every dropdown model
    python scripts/test_models.py openai/gpt-6-luna    # just these
Exit code 1 if any model fails.
"""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Make the src-layout package importable when run without `pip install -e .`.
_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from briefing.config import CONFIG_JSON, model_para
from briefing.llm import completion, model_limits, price_label
from briefing.llm import pricing, router
from briefing.web.app.config_schema import MODEL_OPTIONS, PROVIDER_SEED

APP_CONFIG = Path.home() / "Library" / "Application Support" / "Briefing" / "data" / "config.json"


def _providers() -> dict:
    """provider id -> (api_key, base_url)."""
    saved = []
    for path in (CONFIG_JSON, APP_CONFIG):
        if path.exists():
            saved = json.loads(path.read_text(encoding="utf-8")).get("PROVIDERS") or []
            break
    rows = {p["id"]: p for p in PROVIDER_SEED} | {p["id"]: p for p in saved if p.get("id")}
    return {pid: (os.environ.get(f"{pid.upper()}_API_KEY") or row.get("api_key", ""), row.get("base_url", ""))
            for pid, row in rows.items()}


def _check(model: str, providers: dict) -> tuple[bool, str]:
    provider, _, name = model.partition("/")
    key, base = providers.get(provider, ("", ""))
    if not key:
        return False, f"no API key for provider '{provider}'"
    try:
        resp = completion(
            model=name,
            messages=[{"role": "user", "content": "hello world"}],
            api_key=key,
            api_base=base,
            temperature=model_para["temperature"],
            presence_penalty=model_para["presence_penalty"],
            max_tokens=model_limits(name)["max_output"],
            timeout=(20, 180),
        )
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:200]}"
    if resp.get("error") is not None:
        err = resp["error"]
        return False, str(err.get("message") if isinstance(err, dict) else err)[:200]
    text = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    if not text.strip():
        return False, f"empty answer (finish_reason={resp['choices'][0].get('finish_reason')})"
    return True, text.strip()[:40]


def main() -> int:
    models = sys.argv[1:] or MODEL_OPTIONS
    pricing.refresh()   # the import starts it in the background; a fresh checkout has no table yet
    providers = _providers()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda m: _check(m, providers), models))

    width = max(len(m) for m in models)
    failed = 0
    print()
    for model, (ok, detail) in zip(models, results):
        provider, _, name = model.partition("/")
        url = router.chat_url(providers.get(provider, ("", ""))[1])
        notes = []
        dropped = sorted(router._rejected.get((url, name), ()))
        if dropped:
            notes.append("dropped " + ", ".join(dropped))
        if not price_label(model):
            notes.append("no price")
        failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'}  {model:<{width}}  {detail}" + (f"  [{'; '.join(notes)}]" if notes else ""))
    print(f"\n{len(models) - failed}/{len(models)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

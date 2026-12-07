import json
import os
import re
import secrets
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

__version__ = "1.0.0"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# Mealie's parser enum is nlp | brute | openai. "ai" is accepted as an alias.
PARSER_ALIASES = {"ai": "openai", "openai": "openai", "nlp": "nlp", "brute": "brute"}


def normalize_parser(value: str) -> str:
    return PARSER_ALIASES.get((value or "").strip().lower(), "nlp")


MEALIE_URL = os.getenv("MEALIE_URL", "http://mealie:9000").rstrip("/")
MEALIE_TOKEN = os.getenv("MEALIE_TOKEN", "").strip()
DEFAULT_PARSER = normalize_parser(os.getenv("PARSER_MODE", "nlp"))
DEFAULT_CREATE_FOODS = env_bool("CREATE_MISSING_FOODS", True)
AUTO_PARSE_ENABLED = env_bool("AUTO_PARSE_ENABLED", False)
AUTO_PARSE_INTERVAL_MIN = max(1, int(os.getenv("AUTO_PARSE_INTERVAL_MIN", "30")))
BACKUP_BEFORE_BULK = env_bool("BACKUP_BEFORE_BULK", True)
REQUEST_DELAY_SEC = float(os.getenv("REQUEST_DELAY_SEC", "1.0"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
HELPER_USER = os.getenv("HELPER_USER", "").strip()
HELPER_PASSWORD = os.getenv("HELPER_PASSWORD", "").strip()

STATE_FILE = DATA_DIR / "state.json"

LOGS = deque(maxlen=400)
JOB_LOCK = threading.Lock()
STATE = {
    "running": False,
    "current_job": None,
    "last_run": None,
    "last_summary": "Idle",
    "auto_enabled": AUTO_PARSE_ENABLED,
    "interval_min": AUTO_PARSE_INTERVAL_MIN,
    "default_parser": DEFAULT_PARSER,
    "token_set": bool(MEALIE_TOKEN),
    "version": __version__,
}

SESSION = requests.Session()


def log(msg: str):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    LOGS.append(line)


def api(method: str, path: str, timeout: int = 30, **kwargs) -> requests.Response:
    hdrs = {"Authorization": f"Bearer {MEALIE_TOKEN}", "Accept": "application/json"}
    r = SESSION.request(method, f"{MEALIE_URL}{path}", headers=hdrs, timeout=timeout, **kwargs)
    r.raise_for_status()
    return r


# ---------------------------------------------------------------------------
# Persistent "already tried" memory, so the scheduler doesn't re-send the same
# unparseable recipe to the (possibly paid) AI parser every interval.
# ---------------------------------------------------------------------------
def load_attempted() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_attempted(data: dict):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(STATE_FILE)
    except Exception as exc:
        log(f"Could not save state file: {exc}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def singular_key(text: str) -> str:
    s = norm(text)
    if s.endswith("ies") and len(s) > 4:
        return s[:-3] + "y"
    if re.search(r"(oes|ches|shes|xes|sses|zes)$", s):
        return s[:-2]
    if s.endswith("s") and not s.endswith("ss") and len(s) > 3:
        return s[:-1]
    return s


def api_get_paginated(path: str, per_page: int = 200) -> list[dict]:
    results, page = [], 1
    while True:
        data = api("GET", path, params={"page": page, "perPage": per_page}).json()
        if isinstance(data, list):
            return results + data
        items = data.get("items") or []
        results.extend(items)
        total_pages = data.get("total_pages") or data.get("totalPages")
        if not items or (total_pages and page >= total_pages) or len(items) < per_page:
            return results
        page += 1


def create_mealie_backup() -> bool:
    try:
        api("POST", "/api/admin/backups", timeout=300)
        log("Created Mealie backup.")
        return True
    except Exception as exc:
        log(f"Backup failed (token needs admin rights): {exc}")
        return False


def is_unparsed_ing(ing: dict) -> bool:
    if ing.get("referencedRecipe"):
        return False
    note = (ing.get("note") or "").strip()
    has_food = bool(ing.get("food"))
    has_unit = bool(ing.get("unit"))
    has_qty = ing.get("quantity") not in (None, 0)
    return bool(note) and not (has_food or has_unit or has_qty)


def build_index(items: list[dict], fields: tuple[str, ...]) -> dict:
    """Map normalized name/plural/abbreviation/alias -> object."""
    idx = {}
    for it in items:
        keys = [it.get(f) for f in fields]
        keys += [a.get("name") for a in (it.get("aliases") or []) if isinstance(a, dict)]
        for k in keys:
            if k and norm(k) not in idx:
                idx[norm(k)] = it
    return idx


def build_food_index(foods: list[dict]) -> tuple[dict, dict]:
    exact = build_index(foods, ("name", "pluralName"))
    loose = {}
    for k, f in exact.items():
        loose.setdefault(singular_key(k), f)
    return exact, loose


def find_food(name: str, exact: dict, loose: dict):
    return exact.get(norm(name)) or loose.get(singular_key(name))


def remember_food(food: dict, name: str, exact: dict, loose: dict):
    exact[norm(name)] = food
    loose.setdefault(singular_key(name), food)


def ref(obj: dict) -> dict:
    return {"id": obj.get("id"), "name": obj.get("name")}


def fetch_all_recipe_details(recipes: list[dict]) -> list[dict]:
    """Fetch every recipe in full. Raises if any fails, so callers never act on
    a partial picture (critical for pruning)."""
    out = []
    for s in recipes:
        if s.get("slug"):
            out.append(api("GET", f"/api/recipes/{s['slug']}").json())
    return out


# ---------------------------------------------------------------------------
# Parse job
# ---------------------------------------------------------------------------
def run_parse_job(dry_run: bool = True, parser_mode: str = DEFAULT_PARSER,
                  create_foods: bool = DEFAULT_CREATE_FOODS, limit: int = 0,
                  source: str = "manual"):
    if not MEALIE_TOKEN:
        log("ERROR: MEALIE_TOKEN is not set.")
        return
    if not JOB_LOCK.acquire(blocking=False):
        log("Another job is already running; skipping.")
        return

    parser_mode = normalize_parser(parser_mode)
    mode_label = "DRY RUN" if dry_run else "LIVE"
    STATE.update(running=True, current_job=f"parse ({mode_label})")
    try:
        log(f"Starting {source} parse ({mode_label}, parser={parser_mode}, create_foods={create_foods}, limit={limit or 'all'})")

        foods = api_get_paginated("/api/foods")
        units = api_get_paginated("/api/units")
        food_idx, food_loose = build_food_index(foods)
        unit_idx = build_index(units, ("name", "pluralName", "abbreviation", "pluralAbbreviation"))
        recipes = api_get_paginated("/api/recipes", per_page=100)
        log(f"Loaded {len(foods)} foods, {len(units)} units, {len(recipes)} recipes.")

        attempted = load_attempted()
        backup_done = dry_run or not BACKUP_BEFORE_BULK
        updated = created_foods = skipped_units = errors = 0

        for summary in recipes:
            if limit and updated >= limit:
                break
            slug = summary.get("slug")
            if not slug:
                continue
            stamp = summary.get("dateUpdated") or summary.get("updatedAt") or ""
            if source == "auto" and attempted.get(slug) == stamp and stamp:
                continue

            try:
                recipe = api("GET", f"/api/recipes/{slug}").json()
                ingredients = recipe.get("recipeIngredient") or []
                unparsed = [(ing.get("note") or "").strip() for ing in ingredients if is_unparsed_ing(ing)]
                if not unparsed:
                    continue

                # Back up once, lazily, only when there is actually something to change.
                if not backup_done:
                    if not create_mealie_backup():
                        log("Aborting live run because the backup failed. Set BACKUP_BEFORE_BULK=false to override.")
                        break
                    backup_done = True

                payload = api("POST", "/api/parser/ingredients", timeout=120,
                              json={"parser": parser_mode, "ingredients": unparsed}).json()
                parsed_list = payload if isinstance(payload, list) else (
                    payload.get("parsedIngredients") or payload.get("ingredients") or [])
                if len(parsed_list) != len(unparsed):
                    log(f"  {slug}: parser returned {len(parsed_list)} results for {len(unparsed)} lines; skipping recipe.")
                    attempted[slug] = stamp
                    continue

                parsed_iter = iter(parsed_list)
                new_ings, new_foods, changed = [], [], False

                for ing in ingredients:
                    if not is_unparsed_ing(ing):
                        new_ings.append(ing)
                        continue
                    p = next(parsed_iter)
                    p = p.get("ingredient", p)
                    qty = p.get("quantity")
                    food_obj = p.get("food") or {}
                    unit_obj = p.get("unit") or {}

                    # Resolve unit to an existing Mealie unit; never invent units.
                    unit = None
                    if unit_obj.get("name"):
                        unit = unit_obj if unit_obj.get("id") else unit_idx.get(norm(unit_obj["name"]))
                        if not unit:
                            skipped_units += 1
                            log(f"  {slug}: unknown unit '{unit_obj['name']}' in '{ing.get('note')}'; left unparsed.")
                            new_ings.append(ing)
                            continue

                    # Resolve food.
                    food = None
                    fname = (food_obj.get("name") or "").strip()
                    if fname:
                        food = food_obj if food_obj.get("id") else find_food(fname, food_idx, food_loose)
                        if not food and create_foods:
                            if dry_run:
                                food = {"id": None, "name": fname}
                            else:
                                food = api("POST", "/api/foods", json={"name": fname}).json()
                            remember_food(food, fname, food_idx, food_loose)
                            new_foods.append(fname)
                            created_foods += 1

                    if not food and not unit and qty in (None, 0):
                        new_ings.append(ing)
                        continue

                    upd = dict(ing)
                    upd["originalText"] = ing.get("originalText") or ing.get("note")
                    upd["quantity"] = qty if qty is not None else 0
                    upd["unit"] = ref(unit) if unit else None
                    upd["food"] = ref(food) if food else None
                    upd["note"] = p.get("note") or ""
                    upd["display"] = ""  # let Mealie regenerate it
                    new_ings.append(upd)
                    changed = True

                attempted[slug] = stamp
                if not changed:
                    continue

                log(f"{'[dry] ' if dry_run else ''}'{recipe.get('name')}' ({slug}): {len(unparsed)} line(s) parsed"
                    + (f" | new foods: {', '.join(new_foods)}" if new_foods else ""))
                if not dry_run:
                    patch = {"recipeIngredient": new_ings}
                    settings = recipe.get("settings") or {}
                    if settings.get("disableAmount"):
                        patch["settings"] = {**settings, "disableAmount": False}
                    res = api("PATCH", f"/api/recipes/{slug}", json=patch).json()
                    attempted[slug] = res.get("dateUpdated") or res.get("updatedAt") or stamp
                updated += 1
                if REQUEST_DELAY_SEC > 0:
                    time.sleep(REQUEST_DELAY_SEC)
            except Exception as exc:
                errors += 1
                log(f"  {slug}: error {exc}")
                if REQUEST_DELAY_SEC > 0:
                    time.sleep(REQUEST_DELAY_SEC)

        if not dry_run:
            save_attempted(attempted)

        msg = (f"{mode_label} complete: {updated} recipe(s) {'would be ' if dry_run else ''}updated, "
               f"{created_foods} new food(s), {skipped_units} line(s) skipped for unknown units, {errors} error(s).")
        STATE.update(last_summary=msg, last_run=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        if updated or errors or source != "auto":
            log(msg)
    except Exception as exc:
        STATE["last_summary"] = f"Job error: {exc}"
        log(STATE["last_summary"])
    finally:
        STATE.update(running=False, current_job=None)
        JOB_LOCK.release()


# ---------------------------------------------------------------------------
# Foods-only job: creates missing foods, never writes to any recipe.
# ---------------------------------------------------------------------------
def run_foods_only_job(dry_run: bool = True, parser_mode: str = DEFAULT_PARSER, limit: int = 0) -> dict:
    """Scan recipes, run unparsed ingredient lines through Mealie's parser, and
    create any food the parser names that Mealie doesn't have yet.
    The only write this job makes is POST /api/foods (plus a backup if enabled).
    Recipes, units, meal plans and shopping lists are untouched."""
    result = {"dry_run": dry_run, "recipes_scanned": 0, "lines_parsed": 0,
              "already_existed": 0, "new_foods": [], "errors": 0}
    if not MEALIE_TOKEN:
        log("ERROR: MEALIE_TOKEN is not set.")
        return result
    if not JOB_LOCK.acquire(blocking=False):
        log("Another job is already running; skipping.")
        return result

    parser_mode = normalize_parser(parser_mode)
    mode_label = "DRY RUN" if dry_run else "LIVE"
    STATE.update(running=True, current_job=f"foods only ({mode_label})")
    try:
        log(f"Starting foods-only scan ({mode_label}, parser={parser_mode}, limit={limit or 'all'} new foods). Recipes will NOT be modified.")
        foods = api_get_paginated("/api/foods")
        exact, loose = build_food_index(foods)
        recipes = api_get_paginated("/api/recipes", per_page=100)
        log(f"Loaded {len(foods)} foods and {len(recipes)} recipes.")
        backup_done = dry_run or not BACKUP_BEFORE_BULK

        for summary in recipes:
            if limit and len(result["new_foods"]) >= limit:
                break
            slug = summary.get("slug")
            if not slug:
                continue
            try:
                recipe = api("GET", f"/api/recipes/{slug}").json()
                lines = [(i.get("note") or "").strip() for i in recipe.get("recipeIngredient") or [] if is_unparsed_ing(i)]
                result["recipes_scanned"] += 1
                if not lines:
                    continue
                payload = api("POST", "/api/parser/ingredients", timeout=120,
                              json={"parser": parser_mode, "ingredients": lines}).json()
                parsed = payload if isinstance(payload, list) else (
                    payload.get("parsedIngredients") or payload.get("ingredients") or [])
                result["lines_parsed"] += len(parsed)

                recipe_new = []
                for item in parsed:
                    if limit and len(result["new_foods"]) >= limit:
                        break
                    food_obj = (item.get("ingredient", item) or {}).get("food") or {}
                    fname = (food_obj.get("name") or "").strip()
                    if not fname:
                        continue
                    if food_obj.get("id") or find_food(fname, exact, loose):
                        result["already_existed"] += 1
                        continue
                    if dry_run:
                        food = {"id": None, "name": fname}
                    else:
                        if not backup_done:
                            if not create_mealie_backup():
                                log("Aborting: backup failed. Set BACKUP_BEFORE_BULK=false to override.")
                                raise RuntimeError("backup failed")
                            backup_done = True
                        food = api("POST", "/api/foods", json={"name": fname}).json()
                    remember_food(food, fname, exact, loose)
                    result["new_foods"].append(fname)
                    recipe_new.append(fname)

                if recipe_new:
                    log(f"{'[dry] would add' if dry_run else 'Added'} from '{recipe.get('name')}': {', '.join(recipe_new)}")
                if REQUEST_DELAY_SEC > 0:
                    time.sleep(REQUEST_DELAY_SEC)
            except RuntimeError:
                raise
            except Exception as exc:
                result["errors"] += 1
                log(f"  {slug}: error {exc}")

        msg = (f"Foods-only {mode_label} complete: {len(result['new_foods'])} food(s) "
               f"{'would be ' if dry_run else ''}added, {result['already_existed']} already existed, "
               f"{result['errors']} error(s). No recipes changed.")
        STATE.update(last_summary=msg, last_run=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        log(msg)
    except Exception as exc:
        STATE["last_summary"] = f"Foods-only job error: {exc}"
        log(STATE["last_summary"])
    finally:
        STATE.update(running=False, current_job=None)
        JOB_LOCK.release()
    return result


# ---------------------------------------------------------------------------
# Audit / prune
# ---------------------------------------------------------------------------
def collect_usage():
    foods = api_get_paginated("/api/foods")
    units = api_get_paginated("/api/units")
    details = fetch_all_recipe_details(api_get_paginated("/api/recipes", per_page=100))
    used_foods, used_units, unscalable = set(), set(), []
    for rec in details:
        ings = rec.get("recipeIngredient") or []
        structured = False
        for ing in ings:
            if (ing.get("food") or {}).get("id"):
                used_foods.add(ing["food"]["id"]); structured = True
            if (ing.get("unit") or {}).get("id"):
                used_units.add(ing["unit"]["id"]); structured = True
            if ing.get("quantity") not in (None, 0):
                structured = True
        if ings and not structured:
            unscalable.append({"name": rec.get("name"), "slug": rec.get("slug")})
    return foods, units, details, used_foods, used_units, unscalable


def build_audit_report() -> dict:
    foods, units, details, used_foods, used_units, unscalable = collect_usage()
    groups = {}
    for f in foods:
        if f.get("name"):
            groups.setdefault(singular_key(f["name"]), []).append(f["name"])
    unused_foods = [f for f in foods if f.get("id") not in used_foods]
    return {
        "total_recipes": len(details),
        "unscalable_count": len(unscalable),
        "unscalable_recipes": unscalable[:50],
        "duplicate_food_groups": {k: v for k, v in groups.items() if len(v) > 1},
        "unused_foods_count": len(unused_foods),
        "unused_foods_sample": [f.get("name") for f in unused_foods[:40]],
        "unused_units_count": len([u for u in units if u.get("id") not in used_units]),
    }


def with_lock(name: str, fn):
    if not JOB_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Another job is running. Try again when it finishes.")
    STATE.update(running=True, current_job=name)
    try:
        return fn()
    finally:
        STATE.update(running=False, current_job=None)
        JOB_LOCK.release()


def prune_unused_foods(dry_run: bool) -> dict:
    foods, _, _, used, _, _ = collect_usage()  # raises if any recipe can't be read
    unused = [f for f in foods if f.get("id") and f["id"] not in used]
    if dry_run:
        return {"dry_run": True, "would_delete": len(unused), "sample": [f.get("name") for f in unused[:50]]}
    if BACKUP_BEFORE_BULK and unused and not create_mealie_backup():
        raise HTTPException(500, "Backup failed; prune aborted.")
    deleted = 0
    for f in unused:
        try:
            api("DELETE", f"/api/foods/{f['id']}")
            deleted += 1
        except Exception as exc:
            log(f"  could not delete food '{f.get('name')}': {exc}")
    log(f"Pruned {deleted} unused food entries.")
    return {"dry_run": False, "deleted": deleted}


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
scheduler = BackgroundScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not MEALIE_TOKEN:
        log("WARNING: MEALIE_TOKEN is empty. Set it in .env.")
    if AUTO_PARSE_ENABLED:
        scheduler.add_job(run_parse_job, "interval", minutes=AUTO_PARSE_INTERVAL_MIN,
                          kwargs={"dry_run": False, "source": "auto"},
                          id="auto_parse", replace_existing=True, max_instances=1, coalesce=True)
        scheduler.start()
        log(f"Auto-parse active: LIVE every {AUTO_PARSE_INTERVAL_MIN} min with parser={DEFAULT_PARSER}.")
    else:
        log("Auto-parse disabled (AUTO_PARSE_ENABLED=false).")
    yield
    if scheduler.running:
        scheduler.shutdown(wait=False)


security = HTTPBasic(auto_error=False)


def require_auth(request: Request, creds: HTTPBasicCredentials | None = Depends(security)):
    if not HELPER_PASSWORD or request.url.path == "/healthz":
        return
    ok = creds is not None and secrets.compare_digest(creds.username, HELPER_USER or "admin") \
        and secrets.compare_digest(creds.password, HELPER_PASSWORD)
    if not ok:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, headers={"WWW-Authenticate": "Basic"})


app = FastAPI(title="Mealie Helper", version=__version__, lifespan=lifespan, dependencies=[Depends(require_auth)])


class ParseRequest(BaseModel):
    dry_run: bool = True
    parser_mode: Literal["ai", "openai", "nlp", "brute"] = DEFAULT_PARSER
    create_foods: bool = DEFAULT_CREATE_FOODS
    limit: int = 0


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": __version__}


@app.get("/api/status")
def get_status():
    return {**STATE, "logs": list(LOGS)}


@app.post("/api/parse")
def trigger_parse(req: ParseRequest):
    if JOB_LOCK.locked():
        raise HTTPException(409, "A job is already running.")
    threading.Thread(target=run_parse_job, daemon=True, kwargs={
        "dry_run": req.dry_run, "parser_mode": req.parser_mode,
        "create_foods": req.create_foods, "limit": max(0, req.limit)}).start()
    return {"started": True}


class FoodsOnlyRequest(BaseModel):
    dry_run: bool = True
    parser_mode: Literal["ai", "openai", "nlp", "brute"] = DEFAULT_PARSER
    limit: int = 0


@app.post("/api/foods-only")
def trigger_foods_only(req: FoodsOnlyRequest):
    if JOB_LOCK.locked():
        raise HTTPException(409, "A job is already running.")
    threading.Thread(target=run_foods_only_job, daemon=True, kwargs={
        "dry_run": req.dry_run, "parser_mode": req.parser_mode, "limit": max(0, req.limit)}).start()
    return {"started": True}


@app.post("/api/backup")
def trigger_backup():
    return {"ok": with_lock("backup", create_mealie_backup)}


@app.get("/api/audit")
def audit():
    return with_lock("audit", build_audit_report)


@app.post("/api/prune-unused-foods")
def prune(dry_run: bool = True):
    return with_lock("prune", lambda: prune_unused_foods(dry_run))


FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#34d399"/>
      <stop offset="1" stop-color="#0f766e"/>
    </linearGradient>
    <linearGradient id="bowl" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#ffffff"/>
      <stop offset="1" stop-color="#e6fffa"/>
    </linearGradient>
  </defs>
  <rect x="8" y="8" width="240" height="240" rx="56" fill="url(#bg)"/>
  <!-- ingredient lines being parsed into tags -->
  <g stroke-linecap="round">
    <line x1="64" y1="70" x2="118" y2="70" stroke="#ffffff" stroke-opacity=".55" stroke-width="12"/>
    <rect x="132" y="60" width="52" height="20" rx="10" fill="#fef3c7"/>
    <line x1="64" y1="104" x2="100" y2="104" stroke="#ffffff" stroke-opacity=".55" stroke-width="12"/>
    <rect x="114" y="94" width="70" height="20" rx="10" fill="#ffffff"/>
  </g>
  <!-- bowl -->
  <path d="M48 134 H208 a6 6 0 0 1 6 6 C214 182 176 206 128 206 C80 206 42 182 42 140 a6 6 0 0 1 6 -6 Z" fill="url(#bowl)"/>
  <rect x="96" y="204" width="64" height="12" rx="6" fill="#ccfbf1"/>
  <!-- leaf -->
  <path d="M150 166 c14 -18 34 -20 40 -18 c-2 18 -20 30 -40 18 Z" fill="#10b981"/>
  <path d="M152 165 c10 -6 20 -10 30 -12" stroke="#ecfdf5" stroke-width="3" fill="none" stroke-linecap="round"/>
  <!-- sparkle -->
  <path d="M206 34 l6 16 16 6 -16 6 -6 16 -6 -16 -16 -6 16 -6 Z" fill="#fde68a"/>
</svg>"""


@app.get("/favicon.svg", include_in_schema=False)
def favicon():
    return Response(FAVICON_SVG, media_type="image/svg+xml")


@app.get("/", response_class=HTMLResponse)
def index():
    return INDEX_HTML


INDEX_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Mealie Helper</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <style>
    body { font-family: system-ui, sans-serif; background: #111827; color: #f3f4f6; max-width: 960px; margin: 24px auto; padding: 0 16px; }
    .card { background: #1f2937; border-radius: 10px; padding: 16px 20px; margin-bottom: 16px; }
    h1, h2 { margin-top: 0; }
    .row { display: flex; gap: 12px; flex-wrap: wrap; align-items: center; margin-bottom: 12px; }
    button { background: #2563eb; color: white; border: none; padding: 9px 14px; border-radius: 6px; cursor: pointer; font-weight: 600; }
    button:disabled { opacity: .5; cursor: not-allowed; }
    button.sec { background: #374151; } button.warn { background: #d97706; } button.danger { background: #dc2626; }
    select, input[type=number] { background: #111827; color: #f3f4f6; border: 1px solid #374151; padding: 7px 10px; border-radius: 6px; }
    pre { background: #030712; padding: 12px; border-radius: 8px; max-height: 340px; overflow-y: auto; font-size: 12px; line-height: 1.45; white-space: pre-wrap; }
    .badge { padding: 3px 8px; border-radius: 999px; font-size: 12px; background: #065f46; }
    .badge.busy { background: #b45309; } .badge.err { background: #991b1b; }
  </style>
</head>
<body>
  <h1>Mealie Helper <small id="ver" style="font-size:13px;opacity:.6"></small></h1>
  <div class="card">
    <div class="row"><span class="badge" id="statusBadge">Loading...</span><span id="lastSummary"></span></div>
    <div class="row">
      <label>Parser:
        <select id="parserMode">
          <option value="nlp">NLP (built-in)</option>
          <option value="openai">AI (Mealie's OpenAI-compatible setting)</option>
          <option value="brute">Brute</option>
        </select>
      </label>
      <label><input type="checkbox" id="createFoods" checked /> Auto-create missing foods</label>
      <label>Batch limit (0 = all): <input type="number" id="limit" value="5" min="0" style="width:70px" /></label>
    </div>
    <div class="row">
      <button class="act" onclick="runParse(true)">Preview (Dry Run)</button>
      <button class="act warn" onclick="runParse(false)">Run Live Parse</button>
    </div>
    <div class="row">
      <strong>Foods only</strong> <span style="opacity:.7">(adds missing foods, never edits recipes)</span>
      <button class="act" onclick="runFoods(true)">Preview Foods</button>
      <button class="act warn" onclick="runFoods(false)">Add Missing Foods</button>
    </div>
    <div class="row">
      <button class="act sec" onclick="post('/api/backup')">Backup Mealie Now</button>
      <button class="act sec" onclick="runAudit()">Audit Library &amp; Duplicates</button>
      <button class="act danger" onclick="pruneFoods()">Prune Unused Foods</button>
    </div>
  </div>
  <div class="card" id="auditCard" style="display:none"><h2 id="auditTitle">Library Audit</h2><pre id="auditOut"></pre></div>
  <div class="card"><h2>Activity Log</h2><pre id="logOut"></pre></div>
  <script>
    let initialized = false;
    async function refresh() {
      const r = await fetch('/api/status'); const d = await r.json();
      const b = document.getElementById('statusBadge');
      b.className = 'badge' + (!d.token_set ? ' err' : d.running ? ' busy' : '');
      b.textContent = !d.token_set ? 'NO TOKEN' : d.running ? 'RUNNING: ' + d.current_job : (d.auto_enabled ? `AUTO (${d.interval_min}m)` : 'IDLE');
      document.querySelectorAll('button.act').forEach(x => x.disabled = d.running);
      if (!initialized) { document.getElementById('parserMode').value = d.default_parser; document.getElementById('ver').textContent = 'v' + d.version; initialized = true; }
      document.getElementById('lastSummary').textContent = d.last_summary + (d.last_run ? ` (${d.last_run})` : '');
      const el = document.getElementById('logOut');
      const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 20;
      el.textContent = d.logs.join('\\n');
      if (atBottom) el.scrollTop = el.scrollHeight;
    }
    async function post(url, body) {
      const r = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : undefined});
      const d = await r.json().catch(() => ({}));
      if (!r.ok) alert(d.detail || ('Request failed: ' + r.status));
      refresh(); return r.ok ? d : null;
    }
    function runParse(dryRun) {
      if (!dryRun && !confirm('Run LIVE ingredient parse? A Mealie backup is taken first if enabled.')) return;
      post('/api/parse', {dry_run: dryRun, parser_mode: document.getElementById('parserMode').value,
        create_foods: document.getElementById('createFoods').checked,
        limit: parseInt(document.getElementById('limit').value || '0', 10)});
    }
    function runFoods(dryRun) {
      if (!dryRun && !confirm('Add missing foods to Mealie? Recipes will not be changed.')) return;
      post('/api/foods-only', {dry_run: dryRun, parser_mode: document.getElementById('parserMode').value,
        limit: parseInt(document.getElementById('limit').value || '0', 10)});
    }
    function show(title, text) {
      document.getElementById('auditCard').style.display = 'block';
      document.getElementById('auditTitle').textContent = title;
      document.getElementById('auditOut').textContent = text;
    }
    async function runAudit() {
      show('Library Audit', 'Scanning recipes, foods, and units...');
      const r = await fetch('/api/audit'); const d = await r.json();
      show('Library Audit', r.ok ? JSON.stringify(d, null, 2) : (d.detail || 'Audit failed'));
    }
    async function pruneFoods() {
      show('Prune Preview', 'Checking which foods are unused...');
      const p = await post('/api/prune-unused-foods?dry_run=true');
      if (!p) return;
      show('Prune Preview', JSON.stringify(p, null, 2));
      if (!p.would_delete || !confirm(`Delete ${p.would_delete} foods not used by any recipe? (Foods used only in shopping lists or meal plans count as unused.)`)) return;
      const d = await post('/api/prune-unused-foods?dry_run=false');
      if (d) show('Prune Result', JSON.stringify(d, null, 2));
    }
    setInterval(refresh, 2500); refresh();
  </script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# CLI:  docker exec -it mealie-helper python app.py foods-only [--live] [--parser nlp] [--limit N]
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Mealie Helper command line")
    sub = ap.add_subparsers(dest="cmd", required=True)
    fo = sub.add_parser("foods-only", help="Add foods missing from Mealie. Never edits recipes. Dry run unless --live.")
    fo.add_argument("--live", action="store_true", help="Actually create the foods (default is a preview)")
    fo.add_argument("--parser", default=DEFAULT_PARSER, choices=["nlp", "openai", "ai", "brute"])
    fo.add_argument("--limit", type=int, default=0, help="Stop after this many new foods (0 = no limit)")
    args = ap.parse_args()

    if args.cmd == "foods-only":
        res = run_foods_only_job(dry_run=not args.live, parser_mode=args.parser, limit=max(0, args.limit))
        print(json.dumps(res, indent=2))

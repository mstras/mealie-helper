# Changelog

## v1.0.0 — 2026-12-06

The first stable release of **Mealie Helper**. It's a small companion container for [Mealie](https://mealie.io) that parses recipe ingredients, fills in missing foods and keeps your food library tidy. You control it from a web dashboard on port `8095`.

### Features

**Ingredient parsing**
- Finds ingredient lines that are still plain text and runs them through Mealie's own parser (`nlp`, `openai` or `brute`).
- Matches results to existing foods and units, checking name, plural name and aliases, without regard to capitals. Singular and plural forms count as the same food, so "apples" matches an existing "apple".
- Can create foods that are missing. It never invents units: a line whose unit isn't in Mealie, such as "pinch", is left as it is and logged.
- Keeps each line's original text in the ingredient, clears the display text so Mealie rebuilds it, and turns ingredient amounts back on for recipes where they were turned off.
- **Dry run** shows every change before anything is written. A batch limit lets you test on a few recipes first.

**Foods-only mode**
- Adds foods that are missing from Mealie and **never edits a recipe**.
- Runs from the dashboard (**Preview Foods** / **Add Missing Foods**) or the command line:
  `docker exec -it mealie-helper python app.py foods-only [--live] [--limit N] [--parser nlp]`

**Library audit**
- Lists recipes that can't be scaled, likely duplicate foods, and how many foods and units are unused.

**Prune unused foods**
- Always shows a preview first and asks you to confirm. Takes a backup before deleting.
- Stops if any recipe can't be read, so foods that are in use are never deleted because of an incomplete scan.

**Optional auto-parse**
- A scheduler runs live parses on an interval (`AUTO_PARSE_INTERVAL_MIN`). It's **off by default**.
- Remembers which recipes it already tried, in `./data/state.json`, so it doesn't keep sending the same unparseable recipe to a paid AI parser.

### Safety
- Takes a Mealie backup before the first change in any live run (`BACKUP_BEFORE_BULK=true`). If the backup fails, the run stops.
- Only one job runs at a time. Dashboard buttons are disabled while a job is running.
- An error in one recipe is logged and the job moves on to the next.
- Optional dashboard login (HTTP basic auth) through `HELPER_PASSWORD`.

### Deployment
- Docker Compose setup with all settings in `.env` (see `.env.example`). Joins Mealie's existing Docker network, whose name you set with `MEALIE_NETWORK`.
- The image runs as a non-root user (uid 1000) and has a `/healthz` healthcheck, `tzdata` so timestamps follow `TZ`, and OCI labels.
- Saved state lives in a `./data` folder that persists across restarts.

### Upgrade / install notes
- `PARSER_MODE=ai` is accepted as an alias for Mealie's `openai` parser. The AI provider is whatever is configured on the Mealie container itself.
- The `MEALIE_TOKEN` must belong to an **admin** user, or backups won't work.
- Before the first start, run `mkdir -p data && sudo chown 1000:1000 data`.
- Prune only looks at recipe ingredients. A food used only in shopping lists or meal plans counts as unused.

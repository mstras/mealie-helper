<p align="center">
  <img src="assets/banner.png" alt="Mealie Helper" width="800">
</p>

<p align="center">
  <a href="https://github.com/mstras/mealie-helper/releases/latest"><img src="https://img.shields.io/github/v/release/mstras/mealie-helper?color=10b981" alt="release"></a>
  <img src="https://img.shields.io/badge/docker-compose-0f766e" alt="docker compose">
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/changelog-v1.0.0-374151" alt="changelog"></a>
</p>

# Mealie Helper

Small FastAPI + APScheduler companion for Mealie. It has a web dashboard on port `8095` and does four things:

- **Ingredient parsing**: finds unparsed ingredient lines and runs them through Mealie's own parser (`nlp`, `openai` or `brute`). It matches them to existing foods and units and can create foods that are missing. It supports dry runs and takes a backup before any live change.
- **Foods only**: adds foods that aren't in Mealie yet and **never edits a recipe**. The only thing it writes is new foods, plus a backup first if enabled. Details below.
- **Library audit**: lists recipes that can't be scaled, likely duplicate foods (for example "apple" and "apples") and unused foods and units.
- **Prune unused foods**: always shows a preview first, then takes a backup and deletes.
- **Optional auto-parse**: a scheduler that runs live parses on an interval.

## What it does

<p align="center"><img src="assets/flow.png" alt="Plain-text ingredients become structured quantity, unit and food" width="800"></p>

## Dashboard

<p align="center"><img src="assets/dashboard.png" alt="Mealie Helper dashboard showing a dry run and a foods-only preview" width="800"></p>

<sub>Screenshot from sample data: a dry-run parse followed by a foods-only preview.</sub>

## Files
| File | Purpose |
|---|---|
| `docker-compose.yml` | Service definition. It joins Mealie's existing Docker network. |
| `.env.example` | All settings. Copy it to `.env`. |
| `Dockerfile` | Python 3.12 slim image. Runs as non-root uid 1000 and includes a healthcheck. |
| `app.py` | The app. |
| `data/` | Persistent state: which recipes the scheduler already tried. |

## Setup on homeserv
```bash
cd /mnt/two/Containers/mealie-helper
cp .env.example .env
nano .env                       # set MEALIE_TOKEN (admin user), check MEALIE_URL / MEALIE_NETWORK
mkdir -p data && sudo chown 1000:1000 data

# confirm the network name Mealie is on:
docker inspect mealie --format '{{json .NetworkSettings.Networks}}'

docker compose up -d --build
docker compose ps               # should become "healthy"
```
Then open `http://<homeserv-ip>:8095`. Run a **Preview (Dry Run)** with the batch limit set to 5, check the log, then run a small live batch. After that looks right, set `AUTO_PARSE_ENABLED=true` and run `docker compose up -d`.

## Foods-only mode
This reads your recipes' unparsed ingredient lines and runs them through Mealie's parser. It works out which foods they mention and creates any that Mealie doesn't have. Recipes, units, meal plans and shopping lists are not touched. Recipes stay unlinked until you run a normal parse.

There are two ways to run it:
- **Dashboard:** click **Preview Foods** to see the list, then **Add Missing Foods**. The batch limit is the maximum number of new foods.
- **Command line:**
  ```bash
  docker exec -it mealie-helper python app.py foods-only              # preview only
  docker exec -it mealie-helper python app.py foods-only --live       # create them
  docker exec -it mealie-helper python app.py foods-only --live --limit 20 --parser nlp
  ```

Matching ignores capitals and checks each food's name, plural name and aliases. It also treats simple singular and plural forms as the same food, so "apples" matches an existing "apple" and no duplicate is created.

## Notes
- **AI parser:** `openai` uses the AI provider configured in Mealie's own container (`OPENAI_API_KEY` / `OPENAI_BASE_URL`). That can be any OpenAI-compatible endpoint, such as Gemini or Ollama. This helper doesn't call any AI itself. `PARSER_MODE=ai` is accepted as an alias for `openai`.
- **Units are never invented.** A parsed unit that doesn't exist in Mealie, such as "pinch", leaves that line unparsed and logs it. Add the unit in Mealie and run the parse again.
- **Prune** only checks recipe ingredients. A food used only in shopping lists or meal plans counts as unused.
- **Dashboard login:** set `HELPER_PASSWORD` in `.env` to turn on basic auth. This is recommended, because the app holds an admin Mealie token. `/healthz` stays open for the healthcheck.
- **Dockhand:** the stack is a standard compose project with `.env`, so it can be imported as-is.

## License

Copyright © 2026 Michael Strasser. All rights reserved. The source code is published for viewing only: it may not be used, copied, modified, hosted or redistributed without written permission. See [LICENSE](LICENSE).

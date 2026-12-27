<img src="logo.png" width="72" alt="Rowmira logo">

# Rowmira: the backend

**See what your spreadsheet is hiding.** Open a sheet and [Rowmira](https://rowmira.vercel.app) shows what
stands out, with the exact rows that prove it. Free, and you can use it without an account.

![Overview: three findings from a café's sales sheet](docs/overview.jpg)

This repo is the API: **FastAPI and DuckDB**, packaged with Docker. The app people see is in the
[frontend repo](https://github.com/ankanhq/datapulse-frontend), with more pictures.

## What it does

- **Opens** CSV, TSV and Excel files, pasted rows, Google Sheets and links to a CSV, up to 25 MB.
- **Reads files the way people keep them** (`tidy.py`): a title above the headings, "Total" rows at the end,
  amounts like ₹1,25,000, day-first dates, older Windows files. When unsure it changes nothing.
- **Finds what stands out** (`insights.py`): busiest days, odd values, blanks, columns that move together
  and changes over time, each with the rows behind it.
- **Answers questions in plain words** (`ask.py`), such as "Which item sold the most in November?" It says
  how it read the question, and names a word it doesn't know instead of guessing.
- **Compares** two periods, two groups or two files.
- **Makes a clean copy** (`cleaning.py`) with only the fixes the owner chose. The original never changes.
- **Shares** a read-only link that can be turned off, and sends a **Monday email** about a linked Google
  Sheet (`weekly.py`).

Everything is worked out with DuckDB, numpy and rules. There is no AI service, so the same file gives the
same answer every time.

![Evidence: eight odd values and the rows that prove them](docs/evidence.jpg)

## Where data goes

An upload goes to a temporary file, is loaded into an in-memory DuckDB table, and the temporary file is
deleted. Rows are dropped after 30 idle minutes, when memory is needed for other files, or on a restart. The
database (Supabase Postgres) keeps file names, column names, row counts, saved reports, share links with
what they show, and Monday email choices. Each person can reach only their own files.

## Tech stack

- **FastAPI** — HTTP API
- **DuckDB** — in-process analytical engine (one table per file)
- **pandas + openpyxl/xlrd** — reading the first sheet of Excel files
- **numpy** — statistics
- **Supabase** — sign-in (Auth) and the Postgres database
- **Docker** — deployment image (used on Render)

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### Sample data (optional, for the "Try sample data" button)

The sample endpoint loads a local file pointed to by `DATAPULSE_DATA_FILE`.
Generate the built-in "story" sample — a small, business-shaped dataset designed
so the findings are strong on first click (a rising trend, one obvious
outlier, a dominant category):

```bash
python generate_data.py --profile story --out data_sample.csv
export DATAPULSE_DATA_FILE=./data_sample.csv
```

For a large stress/scale dataset instead, use the default `random` profile
(e.g. `python generate_data.py --rows 100000 --out data_100k.csv`). The sample is
row-capped on load (`DATAPULSE_SAMPLE_ROWS`, default 50,000) so it stays light.
Uploading and pasting work without any local data file.

## Run

```bash
uvicorn main:app --reload
```

Interactive docs at http://localhost:8000/docs

### Docker

The image makes its own sample file when it is built:

```bash
docker build -t datapulse-api .
docker run --rm -p 8000:8000 -e DATAPULSE_CORS_ORIGINS="http://localhost:5173" datapulse-api
```

## Configuration

All configuration is via environment variables:

| Variable                  | Default                                         | Purpose                                              |
|---------------------------|-------------------------------------------------|------------------------------------------------------|
| `DATAPULSE_CORS_ORIGINS`  | `http://localhost:5173,http://localhost:3000`   | Comma-separated allowed frontend origins.            |
| `DATAPULSE_DATA_FILE`     | `./data_10m.csv`                                | Source file for the sample-data endpoint.            |
| `DATAPULSE_MAX_UPLOAD_MB` | `25`                                            | Per-upload size limit (MB).                          |
| `DATAPULSE_MAX_OPEN_MB`   | `120`                                           | Memory for the rows of open files, in MB.            |
| `DATAPULSE_DATASET_TTL`   | `1800`                                          | Seconds before an idle dataset is evicted.           |
| `DATAPULSE_SAMPLE_ROWS`   | `50000`                                         | Row cap when loading the sample.                     |
| `DATAPULSE_LOADS_PER_MINUTE` | `20`                                         | Files one account may open per minute.               |
| `DATAPULSE_CALLS_PER_MINUTE` | `600`                                        | Calls one account may make per minute.               |
| `REFRESH_SECRET`          | _(optional)_                                    | Shared with the scheduled jobs. Unset turns them off. |
| `ADMIN_EMAILS`            | _(optional)_                                    | Who may open the admin page. Unset means nobody.     |
| `PORT`                    | `8000`                                          | Bind port (Render injects this).                     |
| `SUPABASE_URL`            | _(required for auth)_                           | Supabase project URL (used for JWKS + userinfo).     |
| `SUPABASE_JWT_SECRET`     | _(optional)_                                    | Legacy HS256 secret, accepted as a fallback.         |
| `SUPABASE_SERVICE_ROLE_KEY` | _(optional)_                                  | Needed for deleting accounts and the admin page. Keep it secret.   |
| `DATABASE_URL`            | `sqlite:///./datapulse.db`                      | Postgres URL for the metadata store (Supabase in prod). |

### Accounts & database (Supabase)

Every `/datasets` and `/reports` endpoint requires a valid Supabase access token
(`Authorization: Bearer <token>`) and is scoped to the token's user (`sub`);
guests have one too, from Supabase anonymous sign-in. Requests without a valid token get **401**, and one user's data is never visible
to another (**403**). Tokens are verified against the project **JWKS** (the new
asymmetric ES256/RS256 signing keys), with the legacy **HS256** secret and the
`GET /auth/v1/user` endpoint as fallbacks — set whichever of `SUPABASE_JWT_SECRET`
/ `SUPABASE_SERVICE_ROLE_KEY` your project uses.

Dataset metadata (id, name, source, source URL, schema, row count, `user_id`) and
saved reports persist in the Supabase **Postgres** given by `DATABASE_URL` (host it
in an EU region; Supabase encrypts data at rest). The analysis engine still runs
on in-memory DuckDB — persisting the source URL lets URL-backed datasets be
reloaded and refreshed per user after a restart. With no `DATABASE_URL` set it
falls back to a local SQLite file for dev/CI. **Do not commit any keys** — set
these as environment variables on the host.

## API

All dataset endpoints are scoped to a `dataset_id` returned by one of the load
endpoints (`/datasets`, `/datasets/text`, `/datasets/url`, `/datasets/sample`).

| Method | Path                          | Purpose                                                        |
|--------|-------------------------------|----------------------------------------------------------------|
| GET    | `/`                           | API is up (`active_datasets` count).                           |
| GET    | `/health`                     | API and database are up; 503 if the database isn't.            |
| POST   | `/datasets`                   | Upload a CSV/TSV or Excel (`.xlsx`/`.xls`) file (multipart).    |
| POST   | `/datasets/text`              | Analyze pasted CSV / tab-separated text (`{ text, name }`).     |
| POST   | `/datasets/url`               | Load a public CSV URL (`{ url, name }`) — e.g. a Google Sheet published to the web as CSV. |
| POST   | `/datasets/sample`            | Load the bundled sample dataset.                               |
| POST   | `/datasets/{id}/refresh`      | Re-fetch a URL-backed dataset's source and replace its data in place. |
| GET    | `/datasets/{id}/summary`      | Row/column counts and per-column stats.                        |
| GET    | `/datasets/{id}/query`        | Paginated, sortable, filterable rows.                          |
| GET    | `/datasets/{id}/export`       | Stream the filtered + sorted view as CSV.                      |
| GET    | `/datasets/{id}/chart`        | Aggregated data for charting (adapts to the column type).      |
| GET    | `/datasets`                   | Your recent files.                                             |
| DELETE | `/datasets/{id}`              | Remove one file from your list, for good.                      |
| POST   | `/datasets/{id}/ask`          | Answer a question in plain words (`{ question }`).             |
| GET    | `/datasets/{id}/questions`    | Questions worth asking of this file, with answers.             |
| GET    | `/datasets/{id}/insights`     | The findings. Takes `mode` and `filters`.                      |
| GET    | `/datasets/{id}/rows`         | The exact rows behind a finding. Takes `rowids`.               |
| GET    | `/datasets/{id}/compare`      | The numbers for one side of a comparison.                      |
| GET    | `/datasets/{id}/problems`     | Repeated rows, mixed spellings, blanks and odd numbers.        |
| POST   | `/datasets/{id}/clean`        | A clean CSV copy with the chosen fixes.                        |
| POST   | `/datasets/{id}/auto-refresh` | Refresh a linked sheet `hourly`, `daily` or `off`.             |
| GET, POST, DELETE | `/datasets/{id}/share` | See, turn on or turn off the share link.                   |
| GET    | `/shared/{token}`             | What a share link shows.                                       |
| GET, POST, DELETE | `/datasets/{id}/weekly` | See, turn on or turn off the Monday email.                |
| GET    | `/datasets/{id}/weekly/preview` | The Monday email as it would look now.                       |
| POST   | `/reports`                    | Save a report.                                                 |
| GET    | `/reports/{token}`            | Open a saved report. Only the account that made it can.        |
| GET, PUT, DELETE | `/account/picture`  | Your profile picture.                                          |
| DELETE | `/account`                    | Delete your account and everything it owns.                    |

The `/admin` and `/internal` endpoints are for the owner and the scheduled jobs. The full list is at `/docs`
when you run it.

Each load endpoint returns `{ dataset_id, name, source, source_url, row_count, columns }`,
where `columns` is `[{ name, type, sql_type }]` and `type` is one of
`number` / `date` / `text`. `source` is `upload` / `paste` / `sample` / `url`, and
`source_url` is set only for `url` datasets (so they can be refreshed).

### Connecting a Google Sheet (or any public CSV URL)

`POST /datasets/url` fetches a public CSV **server-side** and loads it through the
exact same parsing/schema-detection path as an upload; the URL is stored so
`POST /datasets/{id}/refresh` can re-pull the latest data in place. Any
Google Sheets link works once the sheet is shared with **Anyone with the link**
(it is turned into Google's CSV export of the open tab), and so do **Publish to
web** links. Either way the sheet is **public** to whoever has the link, so this is
for personal / non-confidential sheets only. The fetch is guarded against SSRF: only `http`/`https`, redirects are
re-validated at every hop, and URLs resolving to private/loopback/link-local
addresses (including via NAT64 / IPv4-mapped IPv6) are refused; responses are
size-capped like uploads.

### Query parameters

`/query` and `/export` accept `sort_by`, `sort_order` (`asc`/`desc`), and
`filters` — a JSON array of `{ col, op, value }`. Allowed operators per column
type: numbers `eq`/`neq`/`gte`/`lte`, dates `gte`/`lte`, text `contains`/`eq`/`neq`.
`/query` also takes `page` and `page_size`.

`/chart` takes `chart_type` (`category_counts` | `time_series` |
`numeric_histogram`), `column`, plus `agg` (`count`/`avg`/`sum`), `y_column`, and
`interval` for time series. The time-series interval is chosen automatically to
keep the number of buckets readable.

### Examples

```bash
# Every call needs a Supabase access token
AUTH="Authorization: Bearer $TOKEN"

# Load the sample and keep its id
DSID=$(curl -s -X POST -H "$AUTH" localhost:8000/datasets/sample | python3 -c "import sys,json;print(json.load(sys.stdin)['dataset_id'])")

curl -H "$AUTH" "localhost:8000/datasets/$DSID/summary"
curl -H "$AUTH" "localhost:8000/datasets/$DSID/query?page=1&page_size=20"
curl -H "$AUTH" "localhost:8000/datasets/$DSID/insights"
curl -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"question": "How many rows are there?"}' "localhost:8000/datasets/$DSID/ask"

# Upload your own file
curl -H "$AUTH" -F "file=@mydata.csv" localhost:8000/datasets
```

## Security

Uploaded column names are validated against each dataset's detected schema and
quoted before use, and every user-supplied value is passed as a bound parameter,
so the dynamically-built SQL is not injectable. Excel files are read with pandas
(first sheet only) and converted to CSV, then go through the exact same parsing
path as a normal CSV.

## Deployment

See [DEPLOY.md](DEPLOY.md) for deploying the backend to Render and the frontend
to Vercel.

### Keep-alive

Render's free tier sleeps after about 15 minutes without traffic, and Supabase pauses
free projects after about a week without activity. If Supabase is paused, sign-in fails
and this API can't start. A scheduled workflow
([keepalive.yml](.github/workflows/keepalive.yml)) calls `GET /health`, which wakes the
server and queries the database.

GitHub runs it on a best-effort basis and **turns it off after 60 days without a commit**.
For something steadier, point a free uptime monitor at `/health`. Set a `KEEPALIVE_URL`
repository variable (ending in `/health`) to use your own deployment.

## License

[MIT](LICENSE)

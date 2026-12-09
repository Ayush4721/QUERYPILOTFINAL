# QueryPilot AI

AI-powered database analytics application for uploading datasets, querying them with natural language, and building visualizations.

## Architecture

- **Backend:** FastAPI, Pydantic, DuckDB, Pandas and PyArrow
- **Frontend:** React, TypeScript, Vite and Recharts
- **Workspaces:** each workspace has an isolated persistent DuckDB database file
- **AI:** Gemini integration with configurable environment variables
- **Security:** SQL validation, bounded write previews, and explicit confirmation

## Run locally

```powershell
cd C:\QUERY_PILOT
.\.venv\Scripts\python.exe -m ensurepip --upgrade
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
cd frontend
npm install
npm run dev
```

In a second terminal:

```powershell
cd C:\QUERY_PILOT\backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Open `http://localhost:5173`.

If a newly installed `npm` command is not recognized in the current VS Code
terminal, restart VS Code or add Node to that terminal's PATH:

```powershell
$env:PATH = "C:\Program Files\nodejs;$env:PATH"
```

## Phase 2: datasets

The Datasets page accepts CSV, XLSX, XLS, and Parquet files (up to 100 MB per
file and 100 MB combined per request by default; configure `MAX_UPLOAD_MB`,
`MAX_UPLOAD_COUNT`, and `MAX_TOTAL_UPLOAD_MB`). Uploaded data is materialized into
persistent DuckDB tables. Tables are listed with schema and row counts, can be
previewed with pagination, and can be removed from the workspace. The Query
Workspace also supports uploading and selecting datasets, automatically previews
the selected table, and offers downloads of the current working data.

Each browser profile stores a UUID in local storage and sends it as the
`X-Workspace-ID` header. The API stores each workspace in a separate
`workspace.duckdb` file under `backend/storage/workspaces`. This separates
workspace data, but the UUID is an identifier—not authentication. Add
authentication and authorization before exposing the service to multiple
untrusted users.

Dataset API endpoints:

- `POST /api/upload` — multipart field `files`, supports multiple uploads
- `GET /api/datasets` — list datasets and schemas
- `GET /api/datasets/{table_name}` — get dataset metadata
- `GET /api/datasets/{table_name}/preview?limit=50&offset=0` — preview rows
- `POST /api/datasets/{table_name}/delete-preview` — preview dataset removal
- `DELETE /api/datasets/{table_name}` — remove with a preview confirmation token
- `DELETE /api/datasets` — remove all datasets from the current workspace
- `GET /api/dashboard` — dataset and row totals

The in-app **API Documentation** page contains the full endpoint reference,
request formats, response summaries, and a workspace-scoped cURL example.
FastAPI's interactive OpenAPI page is available at `/docs` in development and
is disabled in production.

## Phase 3: natural-language queries

Set `GEMINI_API_KEY` in `backend/.env` to enable live query generation. The
model is selected by `GEMINI_MODEL`. Without a key, the query API returns a
clear configuration error; tests use mocked model responses and do not need a
key.

- `GET /api/schema` — inspect the available workspace schemas
- `POST /api/query` — send `{"question":"..."}` to generate and run a query

Generated SQL is parsed by DuckDB. QueryPilot then checks statement type,
workspace table references, and external-access capabilities; DuckDB resolves
columns, types, and the rest of the SQL during execution. SELECT queries may use
DuckDB-native syntax such as CTEs, windows, QUALIFY, PIVOT/UNPIVOT, UNNEST, and
native join forms. Multiple statements, system or non-workspace tables, and
file/URL access functions remain blocked. Queries run through a read-only
workspace connection with external access disabled and locked. Results are
limited to `QUERY_RESULT_LIMIT` rows without rewriting the SQL. Query execution
also has configurable `QUERY_TIMEOUT_SECONDS`, `QUERY_MEMORY_LIMIT_MB`
(default 1024), and `QUERY_THREADS` (default 2) limits. Simple equality joins
may be profiled for overlap and row-multiplication risks before execution.

## Phase 4: multi-table joins

The query generator can produce DuckDB-supported join forms, including chained
joins and aggregations. Join relationship metadata is used for optional
overlap/cardinality checks on simple equality joins; it does not restrict
DuckDB's SQL syntax. The query generator is instructed to alias projected
columns when names would otherwise be duplicated.

Run backend tests from the project root:

```powershell
cd C:\QUERY_PILOT\backend
..\.venv\Scripts\python.exe -m pytest -q
```

Run frontend behavior tests and the production build from `frontend`:

```powershell
npm test
npm run build
```

## Phase 5: safe write operations

Natural-language requests may propose `INSERT ... VALUES`, `UPDATE` and
`DELETE` statements with a `WHERE` condition, a basic `CREATE TABLE` with
explicit columns and supported simple types, or an explicitly requested
`DROP TABLE` for an uploaded source dataset. SQL is validated against the
workspace schema and target column types. `DROP DATABASE`, `DROP SCHEMA`,
`ALTER`, subqueries in writes, function-based values, and unrestricted table
operations are rejected.

Writes are first executed inside a transaction and rolled back. The UI displays
the affected rows and asks for explicit confirmation. Large `UPDATE` and
`DELETE` previews are highlighted at
`LARGE_MUTATION_CONFIRMATION_THRESHOLD` rows (default `1000`). Confirmation
executes the exact saved statement once, using a workspace-bound, hashed token
that expires after five minutes. Mutation previews are rechecked against the
current rows before confirmation. `DROP TABLE` always requires confirmation.
Successful mutations refresh dataset metadata and previews; downloads export
the current working table. Created tables and confirmed joined results are
registered as workspace datasets. Joined results retain their source table
provenance and are separate copies; editing one never modifies its source
tables.

- `POST /api/query/confirm` — execute a previously previewed write using
  `{"confirmation_token":"..."}`.
- `POST /api/datasets/{table_name}/delete-preview` — return the table metadata,
  a sample of its rows, and a one-time token.
- `DELETE /api/datasets/{table_name}` — confirm removal with the token in the
  JSON request body.

Workspace IDs still provide data separation only, not authentication. Do not
expose this service to untrusted users without adding authentication and
authorization.

## Phase 6: visualizations

The Visualizations page charts the latest successful SELECT result. Choose a
bar, line, area, or pie chart and select the category and numeric measure.
Charts require rows and compatible fields. Visualizations can be saved to the
workspace and reloaded after restart.

## Phase 7: dashboard, query history, and saved charts

Generated query responses are stored in the workspace database and exposed in
the Query History page, including status, SQL, execution duration, and bounded
result rows. The Overview dashboard shows recent activity and query success or
failure totals. Saved visualizations retain their source query result and chart
configuration across restarts.

- `GET /api/history?limit=50` — retrieve recent query history (maximum 100).
- `DELETE /api/history` — delete query history and its saved visualizations.
- `GET /api/visualizations` — list saved charts.
- `POST /api/visualizations` — save a chart configuration for an executed
  SELECT result.
- `DELETE /api/visualizations/{visualization_id}` — remove a saved chart.

History and saved charts are isolated by workspace, but workspace IDs are not
authentication credentials.

## Phase 8: runtime and deployment

Runtime settings are validated at startup. Production mode disables the
interactive API documentation, restricts CORS to explicit origins, and adds
security headers. Readiness is available at `GET /ready`; it checks that the
workspace storage directory can be created.

To run the containerized deployment from the project root:

```powershell
Copy-Item backend\.env.example backend\.env
docker compose up --build
```

Open `http://localhost:8080`. The frontend proxy is the only published service;
the API runs as a non-root user on the private Compose network, with workspace
databases stored in a persistent named volume. Add `GEMINI_API_KEY` to
`backend\.env` to enable Gemini. Revoke and replace any real key that may have
been present in an environment example or committed file.

For a public deployment, terminate HTTPS at a trusted reverse proxy, configure
`ALLOWED_ORIGINS` for the public origin, adjust the proxy upload limit together
with the upload size settings, and add authentication and authorization. Workspace
UUIDs provide isolation only; they are not credentials. The example Compose
configuration is a single-instance setup and is not designed for horizontal
scaling.

## Phase 9: dataset export and context-aware writes

The Datasets preview can download the current DuckDB table as CSV or XLSX.
Exports read the materialized table, so successful confirmed INSERT, UPDATE,
and DELETE operations are included. CSV exports are written in bounded batches;
XLSX exports use a write-only worksheet and are limited to Excel's maximum
worksheet row count.

- `GET /api/datasets/{table_name}/download?format=csv` — download the current
  table as CSV.
- `GET /api/datasets/{table_name}/download?format=xlsx` — download the current
  table as Excel.
- `POST /api/query/materialize-preview` — preview a successful joined SELECT as
  a separate generated dataset and receive a short-lived confirmation token.
  Include an optional `name` (maximum 100 characters) to choose its dataset
  name; spaces and punctuation are converted to underscores for the table name.
- `POST /api/query/materialize-confirm` — create and register the full joined
  result using `{"confirmation_token":"..."}`.

The query workspace lets users select an active dataset. `POST /api/query`
accepts an optional `active_table` table name alongside `question`; requests
from the UI include the selected table. An explicit dataset name in a write
request takes precedence over that selection. If no single target can be
established, the API asks for clarification rather than selecting a table
implicitly. SQL writes remain limited to one source table; joined and derived
results are not directly editable. A successful joined SELECT can be previewed
and explicitly materialized as a separate editable dataset; all result rows
are stored, the original source datasets remain unchanged, and the generated
dataset can then use the existing CSV or Excel download endpoints after CRUD.
Materialization is bound to the workspace and saved query, expires after five
minutes, and is rejected if the joined data changes after preview. Successful
confirmed writes refresh the affected dataset preview and its metadata.
Clarifications can be answered with Enter (Shift+Enter inserts a newline).

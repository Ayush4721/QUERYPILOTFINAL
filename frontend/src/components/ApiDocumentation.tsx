import { useMemo, useState } from "react";
import { workspaceId } from "../services/api";

type HttpMethod = "GET" | "POST" | "DELETE";

interface Endpoint {
  method: HttpMethod;
  path: string;
  summary: string;
  details: string;
  request?: string;
  response: string;
}

interface EndpointGroup {
  title: string;
  description: string;
  endpoints: Endpoint[];
}

const endpointGroups: EndpointGroup[] = [
  {
    title: "Health",
    description: "Service status and storage readiness. No workspace header is needed.",
    endpoints: [
      {
        method: "GET",
        path: "/health",
        summary: "Check API status",
        details: "Returns the service name and environment when the API process is responding.",
        response: "200 — { status, app, environment }",
      },
      {
        method: "GET",
        path: "/ready",
        summary: "Check storage readiness",
        details: "Checks that workspace storage can be created and written.",
        response: '200 — { status: "ready" }; 503 — storage is unavailable.',
      },
    ],
  },
  {
    title: "Workspace",
    description: "Workspace routes require the X-Workspace-ID header.",
    endpoints: [
      {
        method: "GET",
        path: "/api/dashboard",
        summary: "Get workspace totals",
        details: "Returns dataset counts, row totals, recent queries, and query success/failure counts.",
        response: "200 — { total_datasets, total_rows, available_tables, recent_queries, query_stats }",
      },
      {
        method: "GET",
        path: "/api/schema",
        summary: "Inspect workspace schema",
        details: "Lists available datasets and their columns.",
        response: "200 — Dataset[]",
      },
      {
        method: "GET",
        path: "/api/history?limit=50",
        summary: "List query history",
        details: "Returns recent saved queries. limit is an integer from 1 to 100 and defaults to 50.",
        request: "Query parameter: limit (1–100, default 50).",
        response: "200 — { items: QueryHistoryEntry[], total }",
      },
      {
        method: "DELETE",
        path: "/api/history",
        summary: "Delete all query history",
        details: "Clears saved queries and their saved visualizations for this workspace. Datasets are kept.",
        response: "200 — { deleted_queries, deleted_visualizations }",
      },
    ],
  },
  {
    title: "Datasets",
    description: "Upload, inspect, export, and remove datasets in a workspace.",
    endpoints: [
      {
        method: "POST",
        path: "/api/upload",
        summary: "Upload datasets",
        details: "Accepts CSV, XLSX, XLS, and Parquet files. Per-file size, combined size, and file-count limits are configurable.",
        request: "multipart/form-data with one or more files in the files field.",
        response: "201 — { datasets: Dataset[], errors: [{ filename, message }] }. 400 if nothing imports; 413 if upload limits are exceeded.",
      },
      {
        method: "GET",
        path: "/api/datasets",
        summary: "List datasets",
        details: "Lists datasets for this workspace.",
        response: "200 — Dataset[]",
      },
      {
        method: "DELETE",
        path: "/api/datasets",
        summary: "Delete all datasets",
        details: "Permanently deletes every registered dataset and its rows. Query history is kept.",
        response: "200 — { deleted_count }",
      },
      {
        method: "GET",
        path: "/api/datasets/{table_name}",
        summary: "Get dataset metadata",
        details: "Returns metadata for one dataset.",
        response: "200 — Dataset; 404 — dataset not found.",
      },
      {
        method: "GET",
        path: "/api/datasets/{table_name}/preview?limit=50&offset=0",
        summary: "Preview dataset rows",
        details: "Returns a page of rows and metadata. limit is 1–500 (default 100); offset must be zero or greater.",
        request: "Path: table_name. Query: limit, offset.",
        response: "200 — Dataset metadata plus { rows, limit, offset }; 404 — dataset not found.",
      },
      {
        method: "GET",
        path: "/api/datasets/{table_name}/download?format=csv",
        summary: "Download dataset",
        details: "Exports current table contents as CSV or XLSX.",
        request: "Path: table_name. Query: format=csv or format=xlsx.",
        response: "200 — file download; 404 — dataset not found; 413 — export exceeds a format limit.",
      },
      {
        method: "POST",
        path: "/api/datasets/{table_name}/delete-preview",
        summary: "Preview dataset deletion",
        details: "Returns dataset details, up to 20 sample rows, and a short-lived confirmation token.",
        request: "Path: table_name. No request body.",
        response: "200 — { confirmation_token, dataset, rows }; 404 — dataset not found.",
      },
      {
        method: "DELETE",
        path: "/api/datasets/{table_name}",
        summary: "Delete one dataset",
        details: "Deletes a dataset only when given the token returned by its delete-preview request.",
        request: 'JSON body: { "confirmation_token": "..." }',
        response: "200 — { table_name, deleted }; 404 — dataset not found; 409 — invalid, expired, or stale token.",
      },
    ],
  },
  {
    title: "Queries",
    description: "Generate natural-language queries, confirm safe writes, or use query results.",
    endpoints: [
      {
        method: "POST",
        path: "/api/query",
        summary: "Generate and run a query",
        details: "Generates SQL from a question and runs a validated SELECT, or previews a write for confirmation. Requires a dataset and a configured Gemini API key.",
        request: 'JSON body: { "question": "Show sales by month", "active_table": "sales" }. active_table is optional.',
        response: "200 — QueryResponse. status: executed, preview_required, needs_clarification, suggestions_required, rejected, or error. 409 — dataset unavailable; 502/503 — AI service error.",
      },
      {
        method: "POST",
        path: "/api/query/confirm",
        summary: "Confirm a previewed write",
        details: "Executes the exact write previewed by POST /api/query. The confirmation token is short-lived and single-use.",
        request: 'JSON body: { "confirmation_token": "..." }',
        response: "200 — QueryResponse; 409 — invalid, expired, or stale token; 504 — operation timed out.",
      },
      {
        method: "POST",
        path: "/api/query/fuzzy-confirm",
        summary: "Use a suggested text match",
        details: "Re-runs a SELECT using one of the exact text values suggested for a no-results query.",
        request: 'JSON body: { "query_id": "UUID", "filter_index": 0, "selected_value": "North" }',
        response: "200 — QueryResponse; 404 — query not found; 409 — query or selection is no longer valid.",
      },
      {
        method: "POST",
        path: "/api/query/materialize-preview",
        summary: "Preview a joined result as a dataset",
        details: "Previews a successful joined SELECT as a separate dataset. name is optional and defaults to joined_data.",
        request: 'JSON body: { "query_id": "UUID", "name": "joined_data" }',
        response: "200 — { confirmation_token, dataset, rows }; 404 — query not found; 409 — result is not an eligible joined SELECT.",
      },
      {
        method: "POST",
        path: "/api/query/materialize-confirm",
        summary: "Create a joined-result dataset",
        details: "Creates the full materialized dataset using a token from materialize-preview.",
        request: 'JSON body: { "confirmation_token": "..." }',
        response: "200 — Dataset; 409 — invalid, expired, or stale token; 504 — operation timed out.",
      },
    ],
  },
  {
    title: "Visualizations",
    description: "Manage saved charts created from successful query results.",
    endpoints: [
      {
        method: "GET",
        path: "/api/visualizations",
        summary: "List saved visualizations",
        details: "Lists saved visualizations for this workspace.",
        response: "200 — SavedVisualization[]",
      },
      {
        method: "POST",
        path: "/api/visualizations",
        summary: "Save a visualization",
        details: "Saves a chart for a complete, successful SELECT result.",
        request: 'JSON body: { "name": "Revenue by region", "query_id": "UUID", "chart_type": "bar", "x_axis": "region", "y_axis": "revenue" }. chart_type: bar, line, area, or pie.',
        response: "201 — SavedVisualization; 404 — query not found; 422 — query result or chart fields are invalid.",
      },
      {
        method: "DELETE",
        path: "/api/visualizations/{visualization_id}",
        summary: "Delete a saved visualization",
        details: "Removes one saved visualization from this workspace.",
        request: "Path: visualization_id.",
        response: "204 — deleted; 404 — visualization not found.",
      },
    ],
  },
];

export default function ApiDocumentation() {
  const [search, setSearch] = useState("");
  const configuredApiUrl = import.meta.env.VITE_API_URL;
  const baseUrl =
    configuredApiUrl === undefined
      ? "http://localhost:8000"
      : configuredApiUrl || window.location.origin;
  const visibleGroups = useMemo(() => {
    const term = search.trim().toLowerCase();
    if (!term) return endpointGroups;
    return endpointGroups
      .map((group) => ({
        ...group,
        endpoints: group.endpoints.filter((endpoint) =>
          `${endpoint.method} ${endpoint.path} ${endpoint.summary} ${endpoint.details} ${endpoint.request ?? ""} ${endpoint.response}`
            .toLowerCase()
            .includes(term),
        ),
      }))
      .filter((group) => group.endpoints.length > 0);
  }, [search]);
  const endpointCount = endpointGroups.reduce(
    (count, group) => count + group.endpoints.length,
    0,
  );

  return (
    <section className="api-docs-page">
      <header className="api-docs-hero">
        <div>
          <span className="api-docs-kicker">QUERY PILOT API</span>
          <h2>API Documentation</h2>
          <p>Endpoints for datasets, queries, history, and visualizations.</p>
        </div>
        {import.meta.env.DEV ? (
          <a
            className="small-button"
            href={`${baseUrl}/docs`}
            target="_blank"
            rel="noreferrer"
          >
            Open interactive docs
          </a>
        ) : (
          <span className="small-button api-docs-disabled">
            OpenAPI docs disabled in production
          </span>
        )}
      </header>

      <div className="api-docs-basics">
        <article className="api-docs-info">
          <h3>Base URL</h3>
          <code>{baseUrl}</code>
          <span>Local development: http://localhost:8000</span>
        </article>
        <article className="api-docs-info">
          <h3>Workspace header</h3>
          <code>X-Workspace-ID: {workspaceId}</code>
          <span>
            Required for workspace routes. The UUID separates workspace data;
            it is not authentication.
          </span>
        </article>
        <article className="api-docs-info">
          <h3>Content types</h3>
          <code>application/json</code>
          <span>Uploads use multipart/form-data.</span>
        </article>
      </div>

      <div className="api-docs-callout">
        <strong>Write operations are preview-first.</strong>
        <span>
          Query-generated writes and single-dataset deletion need a short-lived
          confirmation token. The token must be used only once.
        </span>
      </div>
      <div className="api-docs-example">
        <div>
          <h3>Quick start</h3>
          <p>List datasets in this browser's current workspace.</p>
        </div>
        <pre>{`curl "${baseUrl}/api/datasets" \\\n  -H "X-Workspace-ID: ${workspaceId}"`}</pre>
      </div>

      <section className="api-docs-models">
        <div className="api-docs-group-heading">
        <h3>Core response shapes</h3>
        <p>Common fields returned by dataset and query endpoints.</p>
        </div>
        <details className="api-model">
        <summary>Dataset</summary>
        <pre>{`{
  "table_name": "sales",
  "source_name": "sales.csv",
  "file_format": "CSV",
  "row_count": 120,
  "column_count": 2,
  "columns": [{ "name": "region", "type": "VARCHAR" }],
  "uploaded_at": "2026-01-01T12:00:00",
  "source_tables": ["sales"]
}`}</pre>
        </details>
        <details className="api-model">
        <summary>QueryResponse</summary>
        <p>
          Includes query_id, question, operation_type, status, sql,
          explanation, error, columns, rows, row_count, has_more,
          execution_time_ms, and confirmation fields. operation_type is
          select, insert, update, delete, create_table, drop_table, or
          clarification. Query statuses are listed on POST /api/query above.
        </p>
        <p>
          A write returns <code>preview_required</code>, row previews, and a
          confirmation token before any changes are made.
        </p>
        </details>
        <details className="api-model">
        <summary>Error response</summary>
        <pre>{`{ "detail": "A message describing the error" }`}</pre>
        <p>Validation errors may return structured details instead of a string.</p>
        </details>
      </section>

      <div className="api-docs-toolbar">
        <div>
          <h3>Endpoints</h3>
          <span>{endpointCount} available</span>
        </div>
        <label className="api-docs-search">
          <span className="visually-hidden">Search API endpoints</span>
          <input
            type="search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="Search endpoints"
          />
        </label>
      </div>

      {visibleGroups.length === 0 ? (
        <div className="dataset-empty">
          <strong>No matching endpoints</strong>
          <span>Try a different search term.</span>
        </div>
      ) : (
        <div className="api-docs-groups">
          {visibleGroups.map((group) => (
            <section className="api-docs-group" key={group.title}>
              <div className="api-docs-group-heading">
                <h3>{group.title}</h3>
                <p>{group.description}</p>
              </div>
              {group.endpoints.map((endpoint) => (
                <details
                  className="api-endpoint"
                  key={`${endpoint.method} ${endpoint.path}`}
                >
                  <summary className="api-endpoint-summary">
                    <span className={`api-method ${endpoint.method.toLowerCase()}`}>
                      {endpoint.method}
                    </span>
                    <code>{endpoint.path}</code>
                    <span>{endpoint.summary}</span>
                  </summary>
                  <div className="api-endpoint-details">
                    <p>{endpoint.details}</p>
                    {endpoint.request && (
                      <div>
                        <h4>Request</h4>
                        <pre>{endpoint.request}</pre>
                      </div>
                    )}
                    <div>
                      <h4>Response</h4>
                      <pre>{endpoint.response}</pre>
                    </div>
                  </div>
                </details>
              ))}
            </section>
          ))}
        </div>
      )}

      <footer className="api-docs-footer">
        <p>
          Errors usually include a <code>detail</code> field. Interactive OpenAPI
          docs are available at <code>/docs</code> in development and disabled in
          production.
        </p>
        <p>
          Workspace IDs are not credentials. Add authentication and
          authorization before exposing the API to untrusted users.
        </p>
      </footer>
    </section>
  );
}

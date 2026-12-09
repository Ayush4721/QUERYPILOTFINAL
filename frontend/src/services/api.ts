const API_URL = import.meta.env.VITE_API_URL ?? "http://localhost:8000";
const WORKSPACE_KEY = "querypilot.workspaceId";

function getWorkspaceId(): string {
  const saved = window.localStorage.getItem(WORKSPACE_KEY);
  if (saved) return saved;

  const workspaceId = window.crypto.randomUUID();
  window.localStorage.setItem(WORKSPACE_KEY, workspaceId);
  return workspaceId;
}

export const workspaceId = getWorkspaceId();

export interface DatasetColumn {
  name: string;
  type: string;
}

export interface Dataset {
  table_name: string;
  source_name: string;
  file_format: string;
  row_count: number;
  column_count: number;
  columns: DatasetColumn[];
  uploaded_at: string;
  source_tables: string[];
}

export interface DatasetPreview extends Dataset {
  rows: Array<Record<string, unknown>>;
  row_ids: number[] | null;
  limit: number;
  offset: number;
}

export interface UploadResponse {
  datasets: Dataset[];
  errors: Array<{ filename: string; message: string }>;
}

export interface QueryResponse {
  query_id: string;
  question: string;
  operation_type:
    | "select"
    | "insert"
    | "update"
    | "delete"
    | "create_table"
    | "drop_table"
    | "clarification";
  status:
    | "executed"
    | "preview_required"
    | "needs_clarification"
    | "suggestions_required"
    | "rejected"
    | "error";
  sql: string;
  explanation: string;
  clarification_question: string;
  error: string;
  confirmation_token: string;
  requires_confirmation: boolean;
  large_mutation: boolean;
  relationships: Array<{
    left_table: string;
    left_column: string;
    right_table: string;
    right_column: string;
    join_type: "inner" | "left" | "right" | "full_outer";
    explanation: string;
  }>;
  suggestions: FuzzyMatchSuggestion[];
  columns: string[];
  rows: Array<Record<string, unknown>>;
  row_count: number;
  has_more: boolean;
  execution_time_ms: number;
  affected_table: string;
}

export interface FuzzyMatchSuggestion {
  filter_index: number;
  column_name: string;
  original_value: string;
  suggested_value: string;
  similarity: number;
}

export interface DatasetDeletionPreview {
  confirmation_token: string;
  dataset: Dataset;
  rows: Array<Record<string, unknown>>;
}

export interface DatasetMaterializationPreview {
  confirmation_token: string;
  dataset: Dataset;
  rows: Array<Record<string, unknown>>;
}

export interface QueryHistoryEntry {
  query_id: string;
  question: string;
  operation_type: QueryResponse["operation_type"];
  status: QueryResponse["status"];
  sql: string;
  explanation: string;
  error: string;
  columns: string[];
  rows: Array<Record<string, unknown>>;
  row_count: number;
  has_more: boolean;
  execution_time_ms: number;
  created_at: string;
}

export interface SavedVisualization {
  visualization_id: string;
  name: string;
  query_id: string;
  chart_type: "bar" | "line" | "area" | "pie";
  x_axis: string;
  y_axis: string;
  question: string;
  sql: string;
  columns: string[];
  rows: Array<Record<string, unknown>>;
  created_at: string;
}

async function request<T>(
  path: string,
  init: RequestInit = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  headers.set("X-Workspace-ID", workspaceId);
  const response = await fetch(`${API_URL}${path}`, { ...init, headers });
  const responseText = await response.text();
  let payload: unknown;

  try {
    payload = responseText ? JSON.parse(responseText) : undefined;
  } catch {
    payload = responseText;
  }

  if (!response.ok) {
    const body = payload as { detail?: unknown } | undefined;
    const detail = body && typeof body === "object" ? body.detail : undefined;
    const message =
      typeof detail === "string"
        ? detail
        : detail
          ? JSON.stringify(detail)
          : `Request failed (${response.status})`;
    throw new Error(message);
  }
  return payload as T;
}

export const api = {
  health: () => request<{ status: string }>("/health"),
  history: (limit = 50) =>
    request<{ items: QueryHistoryEntry[]; total: number }>(
      `/api/history?limit=${limit}`,
    ),
  deleteAllQueries: () =>
    request<{ deleted_queries: number; deleted_visualizations: number }>(
      "/api/history",
      { method: "DELETE" },
    ),
  datasets: () => request<Dataset[]>("/api/datasets"),
  deleteAllDatasets: () =>
    request<{ deleted_count: number }>("/api/datasets", { method: "DELETE" }),
  savedVisualizations: () =>
    request<SavedVisualization[]>("/api/visualizations"),
  saveVisualization: (visualization: {
    name: string;
    query_id: string;
    chart_type: SavedVisualization["chart_type"];
    x_axis: string;
    y_axis: string;
  }) =>
    request<SavedVisualization>("/api/visualizations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(visualization),
    }),
  deleteVisualization: (visualizationId: string) =>
    request<void>(`/api/visualizations/${encodeURIComponent(visualizationId)}`, {
      method: "DELETE",
    }),
  preview: (tableName: string, offset = 0, limit = 50) =>
    request<DatasetPreview>(
      `/api/datasets/${encodeURIComponent(tableName)}/preview?limit=${limit}&offset=${offset}`,
    ),
  insertDatasetRow: (tableName: string, values: Record<string, unknown>) =>
    request<Dataset>(`/api/datasets/${encodeURIComponent(tableName)}/rows`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ values }),
    }),
  updateDatasetRow: (
    tableName: string,
    rowId: number,
    values: Record<string, unknown>,
  ) =>
    request<Dataset>(
      `/api/datasets/${encodeURIComponent(tableName)}/rows/${rowId}`,
      {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ values }),
      },
    ),
  deleteDatasetRow: (tableName: string, rowId: number) =>
    request<Dataset>(
      `/api/datasets/${encodeURIComponent(tableName)}/rows/${rowId}`,
      { method: "DELETE" },
    ),
  query: (question: string, activeTable?: string) =>
    request<QueryResponse>("/api/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, active_table: activeTable ?? null }),
    }),
  downloadDataset: async (
    tableName: string,
    format: "csv" | "xlsx",
  ): Promise<Blob> => {
    const response = await fetch(
      `${API_URL}/api/datasets/${encodeURIComponent(tableName)}/download?format=${format}`,
      { headers: { "X-Workspace-ID": workspaceId } },
    );
    if (!response.ok) {
      const responseText = await response.text();
      let detail: unknown;
      try {
        const payload = JSON.parse(responseText) as { detail?: unknown };
        detail = payload.detail;
      } catch {
        detail = responseText;
      }
      throw new Error(
        typeof detail === "string"
          ? detail
          : detail
            ? JSON.stringify(detail)
            : `Request failed (${response.status})`,
      );
    }
    return response.blob();
  },
  confirmMutation: (confirmationToken: string) =>
    request<QueryResponse>("/api/query/confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirmation_token: confirmationToken }),
    }),
  confirmFuzzyMatch: (
    queryId: string,
    filterIndex: number,
    selectedValue: string,
  ) =>
    request<QueryResponse>("/api/query/fuzzy-confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query_id: queryId,
        filter_index: filterIndex,
        selected_value: selectedValue,
      }),
    }),
  previewQueryMaterialization: (queryId: string, name: string) =>
    request<DatasetMaterializationPreview>(
      "/api/query/materialize-preview",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ query_id: queryId, name }),
      },
    ),
  confirmQueryMaterialization: (confirmationToken: string) =>
    request<Dataset>("/api/query/materialize-confirm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ confirmation_token: confirmationToken }),
    }),
  upload: (
    files: File[],
    onProgress?: (progress: number) => void,
  ): Promise<UploadResponse> => {
    const formData = new FormData();
    files.forEach((file) => formData.append("files", file));
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", `${API_URL}/api/upload`);
      xhr.setRequestHeader("X-Workspace-ID", workspaceId);
      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable) {
          onProgress?.(Math.round((event.loaded / event.total) * 100));
        }
      };
      xhr.onerror = () => reject(new Error("Upload failed due to a network error."));
      xhr.onabort = () => reject(new Error("Upload was cancelled."));
      xhr.onload = () => {
        let payload: unknown;
        try {
          payload = xhr.responseText ? JSON.parse(xhr.responseText) : undefined;
        } catch {
          payload = xhr.responseText;
        }

        if (xhr.status < 200 || xhr.status >= 300) {
          const body = payload as { detail?: unknown } | undefined;
          const detail = body && typeof body === "object" ? body.detail : undefined;
          reject(
            new Error(
              typeof detail === "string"
                ? detail
                : detail
                  ? JSON.stringify(detail)
                  : `Request failed (${xhr.status})`,
            ),
          );
          return;
        }

        onProgress?.(100);
        resolve(payload as UploadResponse);
      };
      xhr.send(formData);
    });
  },
  previewDatasetDeletion: (tableName: string) =>
    request<DatasetDeletionPreview>(
      `/api/datasets/${encodeURIComponent(tableName)}/delete-preview`,
      { method: "POST" },
    ),
  deleteDataset: (tableName: string, confirmationToken: string) =>
    request<{ table_name: string; deleted: boolean }>(
      `/api/datasets/${encodeURIComponent(tableName)}`,
      {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confirmation_token: confirmationToken }),
      },
    ),
};

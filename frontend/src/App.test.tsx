import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { api, type Dataset, type DatasetPreview, type QueryResponse } from "./services/api";

const mocks = vi.hoisted(() => ({
  workspaceId: "test-workspace",
  api: {
    health: vi.fn(),
    history: vi.fn(),
    datasets: vi.fn(),
    savedVisualizations: vi.fn(),
    saveVisualization: vi.fn(),
    deleteVisualization: vi.fn(),
    preview: vi.fn(),
    query: vi.fn(),
    downloadDataset: vi.fn(),
    confirmMutation: vi.fn(),
    confirmFuzzyMatch: vi.fn(),
    previewQueryMaterialization: vi.fn(),
    confirmQueryMaterialization: vi.fn(),
    upload: vi.fn(),
    previewDatasetDeletion: vi.fn(),
    deleteDataset: vi.fn(),
  },
}));

vi.mock("./services/api", () => mocks);

const sales: Dataset = {
  table_name: "sales",
  source_name: "sales.csv",
  file_format: "CSV",
  row_count: 2,
  column_count: 2,
  columns: [
    { name: "id", type: "BIGINT" },
    { name: "amount", type: "DOUBLE" },
  ],
  uploaded_at: "2025-01-01T00:00:00",
  source_tables: ["sales"],
};

function salesPreview(amount: number): DatasetPreview {
  return {
    ...sales,
    rows: [
      { id: 1, amount },
      { id: 2, amount: 20 },
    ],
    limit: 10,
    offset: 0,
  };
}

function mutationPreview(
  operationType: QueryResponse["operation_type"],
  largeMutation = false,
): QueryResponse {
  return {
    query_id: "query-1",
    question: "Update sales",
    operation_type: operationType,
    status: "preview_required",
    sql: operationType === "drop_table" ? "DROP TABLE sales" : "UPDATE sales SET amount = 25",
    explanation: "Preview the requested change.",
    clarification_question: "",
    error: "",
    confirmation_token: "confirmation-token",
    requires_confirmation: true,
    large_mutation: largeMutation,
    relationships: [],
    suggestions: [],
    columns: ["id", "amount"],
    rows: [{ id: 1, amount: 12.5 }],
    row_count: largeMutation ? 2500 : 1,
    has_more: false,
    execution_time_ms: 0,
    affected_table: "sales",
  };
}

function executedMutation(
  operationType: QueryResponse["operation_type"] = "update",
): QueryResponse {
  return {
    ...mutationPreview(operationType),
    status: "executed",
    requires_confirmation: false,
    confirmation_token: "",
    explanation: "The confirmed operation was applied.",
  };
}

function ask(question: string) {
  fireEvent.change(screen.getByLabelText("Your question"), {
    target: { value: question },
  });
  fireEvent.click(screen.getByRole("button", { name: "Ask QueryPilot" }));
}

function installTestStorage() {
  const values = new Map<string, string>();
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
      removeItem: (key: string) => values.delete(key),
      clear: () => values.clear(),
    },
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  installTestStorage();
  window.localStorage.clear();
  vi.mocked(api.health).mockResolvedValue({ status: "ok" });
  vi.mocked(api.datasets).mockResolvedValue([]);
  vi.mocked(api.preview).mockResolvedValue(salesPreview(12.5));
  vi.mocked(api.upload).mockResolvedValue({ datasets: [sales], errors: [] });
  vi.mocked(api.downloadDataset).mockResolvedValue(new Blob(["updated"]));
});

afterEach(() => {
  cleanup();
});

describe("Query Workspace dataset and mutation flows", () => {
  it("requires a user selection before running a suggested exact value", async () => {
    vi.mocked(api.datasets).mockResolvedValue([sales]);
    vi.mocked(api.query).mockResolvedValue({
      ...mutationPreview("select"),
      status: "suggestions_required",
      question: "Find Alic",
      sql: "SELECT * FROM customers WHERE name = 'alic'",
      explanation: "Searches customer names.",
      columns: ["name"],
      rows: [],
      row_count: 0,
      suggestions: [
        {
          filter_index: 0,
          column_name: "name",
          original_value: "alic",
          suggested_value: "Alice",
          similarity: 80,
        },
        {
          filter_index: 0,
          column_name: "name",
          original_value: "alic",
          suggested_value: "Alicia",
          similarity: 67,
        },
      ],
    });
    vi.mocked(api.confirmFuzzyMatch).mockResolvedValue({
      ...mutationPreview("select"),
      status: "executed",
      question: "Find Alic",
      sql: "SELECT * FROM customers WHERE name = 'Alice'",
      explanation: "Executed the selected exact value.",
      columns: ["name"],
      rows: [{ name: "Alice" }],
      row_count: 1,
      suggestions: [],
    });
    render(<App />);

    ask("Find Alic");

    expect(
      await screen.findByText("No exact matches found. Did you mean?"),
    ).toBeTruthy();
    expect(api.confirmFuzzyMatch).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("radio", { name: /Alice/ }));
    fireEvent.click(
      screen.getByRole("button", { name: "Confirm selection" }),
    );

    expect(await screen.findByText("Alice")).toBeTruthy();
    expect(api.confirmFuzzyMatch).toHaveBeenCalledWith(
      "query-1",
      0,
      "Alice",
    );
  });

  it("lets the user keep the original zero-row query", async () => {
    vi.mocked(api.query).mockResolvedValue({
      ...mutationPreview("select"),
      status: "suggestions_required",
      question: "Find Alic",
      sql: "SELECT * FROM customers WHERE name = 'alic'",
      columns: ["name"],
      rows: [],
      row_count: 0,
      suggestions: [
        {
          filter_index: 0,
          column_name: "name",
          original_value: "alic",
          suggested_value: "Alice",
          similarity: 80,
        },
      ],
    });
    render(<App />);

    ask("Find Alic");
    await screen.findByText("No exact matches found. Did you mean?");
    fireEvent.click(
      screen.getByRole("button", { name: "Keep original query" }),
    );

    expect(await screen.findByText("The query returned no rows.")).toBeTruthy();
    expect(api.confirmFuzzyMatch).not.toHaveBeenCalled();
  });

  it("does not show fuzzy matching when the original query returns rows", async () => {
    vi.mocked(api.query).mockResolvedValue({
      ...mutationPreview("select"),
      status: "executed",
      question: "Find Alice",
      sql: "SELECT * FROM customers WHERE name = 'Alice'",
      columns: ["name"],
      rows: [{ name: "Alice" }],
      row_count: 1,
      suggestions: [],
    });
    render(<App />);

    ask("Find Alice");

    expect(await screen.findByText("Alice")).toBeTruthy();
    expect(
      screen.queryByText("No exact matches found. Did you mean?"),
    ).toBeNull();
    expect(api.confirmFuzzyMatch).not.toHaveBeenCalled();
  });

  it("selects an uploaded dataset and loads its real preview", async () => {
    vi.mocked(api.datasets)
      .mockResolvedValueOnce([])
      .mockResolvedValue([sales]);
    render(<App />);

    fireEvent.change(screen.getByLabelText("Upload Dataset"), {
      target: {
        files: [new File(["id,amount\n1,12.5"], "sales.csv", { type: "text/csv" })],
      },
    });

    await waitFor(() => {
      expect(
        (screen.getByLabelText("Active dataset") as HTMLSelectElement).value,
      ).toBe("sales");
    });
    expect(await screen.findByText("12.5")).toBeTruthy();
    expect(api.upload).toHaveBeenCalledOnce();
    expect(api.preview).toHaveBeenCalledWith("sales", 0, 10);
  });

  it("automatically previews another selected dataset", async () => {
    const orders: Dataset = {
      ...sales,
      table_name: "orders",
      source_name: "orders.csv",
      source_tables: ["orders"],
    };
    vi.mocked(api.datasets).mockResolvedValue([sales, orders]);
    vi.mocked(api.preview).mockImplementation(async (tableName) =>
      tableName === "orders" ? { ...salesPreview(30), ...orders } : salesPreview(12.5),
    );
    render(<App />);
    await screen.findByText("12.5");

    fireEvent.change(screen.getByLabelText("Active dataset"), {
      target: { value: "orders" },
    });

    await waitFor(() => {
      expect(api.preview).toHaveBeenCalledWith("orders", 0, 10);
    });
  });

  it("refreshes the selected preview after an update and downloads the latest table", async () => {
    vi.mocked(api.datasets).mockResolvedValue([sales]);
    vi.mocked(api.preview)
      .mockResolvedValueOnce(salesPreview(12.5))
      .mockResolvedValueOnce(salesPreview(25));
    vi.mocked(api.query).mockResolvedValue(mutationPreview("update"));
    vi.mocked(api.confirmMutation).mockResolvedValue(executedMutation());
    Object.defineProperty(window.URL, "createObjectURL", {
      configurable: true,
      value: vi.fn(() => "blob:updated"),
    });
    Object.defineProperty(window.URL, "revokeObjectURL", {
      configurable: true,
      value: vi.fn(),
    });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    render(<App />);
    await screen.findByText("12.5");

    ask("Update the first sales amount");
    fireEvent.click(await screen.findByRole("button", { name: "Confirm update" }));

    expect(await screen.findByText("25")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Download Dataset" }));
    await waitFor(() => {
      expect(api.downloadDataset).toHaveBeenCalledWith("sales", "csv");
    });
  });

  it("clears the stale preview if post-mutation refresh fails", async () => {
    vi.mocked(api.datasets)
      .mockResolvedValueOnce([sales])
      .mockRejectedValue(new Error("dataset list unavailable"));
    vi.mocked(api.query).mockResolvedValue(mutationPreview("update"));
    vi.mocked(api.confirmMutation).mockResolvedValue({
      ...executedMutation(),
      rows: [],
    });
    render(<App />);
    await screen.findByText("12.5");

    ask("Update the first sales amount");
    fireEvent.click(await screen.findByRole("button", { name: "Confirm update" }));

    expect(
      await screen.findByText(
        /The dataset changed, but its preview could not refresh/,
      ),
    ).toBeTruthy();
    expect(screen.queryByText("12.5")).toBeNull();
  });

  it("selects a newly created table and loads its preview", async () => {
    const notes: Dataset = {
      ...sales,
      table_name: "notes",
      source_name: "notes",
      file_format: "GENERATED",
      row_count: 0,
      column_count: 1,
      columns: [{ name: "note", type: "VARCHAR" }],
      source_tables: ["notes"],
    };
    vi.mocked(api.datasets)
      .mockResolvedValueOnce([sales])
      .mockResolvedValue([sales, notes]);
    vi.mocked(api.query).mockResolvedValue({
      ...mutationPreview("create_table"),
      rows: [],
      columns: [],
      row_count: 0,
      affected_table: "notes",
    });
    vi.mocked(api.confirmMutation).mockResolvedValue({
      ...executedMutation("create_table"),
      rows: [],
      columns: [],
      row_count: 0,
      affected_table: "notes",
    });
    vi.mocked(api.preview).mockImplementation(async (tableName) =>
      tableName === "notes"
        ? { ...notes, rows: [], limit: 10, offset: 0 }
        : salesPreview(12.5),
    );
    render(<App />);
    await screen.findByText("12.5");

    ask("Create a notes table");
    fireEvent.click(await screen.findByRole("button", { name: "Confirm create table" }));

    await waitFor(() => {
      expect(
        (screen.getByLabelText("Active dataset") as HTMLSelectElement).value,
      ).toBe("notes");
      expect(api.preview).toHaveBeenCalledWith("notes", 0, 10);
    });
  });

  it("removes a confirmed DROP TABLE from the selector and clears its preview", async () => {
    vi.mocked(api.datasets)
      .mockResolvedValueOnce([sales])
      .mockResolvedValue([]);
    vi.mocked(api.query).mockResolvedValue(mutationPreview("drop_table"));
    vi.mocked(api.confirmMutation).mockResolvedValue({
      ...executedMutation("drop_table"),
      rows: [],
      columns: [],
      row_count: 0,
    });
    render(<App />);
    await screen.findByText("12.5");

    ask("Permanently delete the sales table");
    fireEvent.click(
      await screen.findByRole("button", { name: "Delete table permanently" }),
    );

    await waitFor(() => {
      expect(
        (screen.getByLabelText("Active dataset") as HTMLSelectElement).value,
      ).toBe("");
    });
    expect(screen.queryByText("12.5")).toBeNull();
    expect(await screen.findByText("Table sales was permanently deleted.")).toBeTruthy();
  });

  it.each([
    ["DROP TABLE", mutationPreview("drop_table")],
    ["large UPDATE", mutationPreview("update", true)],
  ])("lets the user cancel a pending %s without confirming it", async (_label, result) => {
    vi.mocked(api.datasets).mockResolvedValue([sales]);
    vi.mocked(api.query).mockResolvedValue(result);
    render(<App />);

    ask("Make a change to sales");
    expect(await screen.findByRole("dialog")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => {
      expect(api.confirmMutation).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog")).toBeNull();
    });
    expect(await screen.findByText("Operation cancelled. No changes were made.")).toBeTruthy();
  });
});

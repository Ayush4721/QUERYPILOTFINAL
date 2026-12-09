import {
  ChangeEvent,
  FormEvent,
  Suspense,
  lazy,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import {
  api,
  Dataset,
  DatasetDeletionPreview,
  DatasetMaterializationPreview,
  DatasetPreview,
  QueryHistoryEntry,
  QueryResponse,
  SavedVisualization,
  workspaceId,
} from "./services/api";
import ClarificationInput from "./components/ClarificationInput";
import ApiDocumentation from "./components/ApiDocumentation";
import FuzzySuggestionPicker from "./components/FuzzySuggestionPicker";
import ThemeToggle from "./ThemeToggle";
import DatasetPicker from "./DatasetPicker";

const VisualizationStudio = lazy(
  () => import("./components/VisualizationStudio"),
);

type Page =
  | "Query Workspace"
  | "Datasets"
  | "Visualizations"
  | "Query History"
  | "Settings"
  | "API Documentation";

type BulkDeleteTarget = "queries" | "datasets";

const ACTIVE_DATASET_KEY = `querypilot.activeDataset.${workspaceId}`;

const navigation: Page[] = [
  "Query Workspace",
  "Datasets",
  "Visualizations",
  "Query History",
  "Settings",
  "API Documentation",
];

export default function App() {
  const [activePage, setActivePage] = useState<Page>("Query Workspace");
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [activeTable, setActiveTable] = useState(
    () => window.localStorage.getItem(ACTIVE_DATASET_KEY) ?? "",
  );
  const activeTableRef = useRef(activeTable);
  const workspacePreviewRequests = useRef(
    new Map<string, { id: number; promise: Promise<DatasetPreview> }>(),
  );
  const workspacePreviewRequestId = useRef(0);
  const [apiStatus, setApiStatus] = useState<"checking" | "online" | "offline">("checking");
  const [loadingDatasets, setLoadingDatasets] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<DatasetPreview | null>(null);
  const [previewing, setPreviewing] = useState("");
  const [workspacePreview, setWorkspacePreview] =
    useState<DatasetPreview | null>(null);
  const [workspacePreviewing, setWorkspacePreviewing] = useState("");
  const [workspacePreviewError, setWorkspacePreviewError] = useState("");
  const [downloadingTable, setDownloadingTable] = useState("");
  const [deletionPreview, setDeletionPreview] =
    useState<DatasetDeletionPreview | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [question, setQuestion] = useState("");
  const [clarification, setClarification] = useState("");
  const [asking, setAsking] = useState(false);
  const [confirmingMutation, setConfirmingMutation] = useState(false);
  const [queryResult, setQueryResult] = useState<QueryResponse | null>(null);
  const [materializationPreview, setMaterializationPreview] =
    useState<DatasetMaterializationPreview | null>(null);
  const [materializing, setMaterializing] = useState(false);
  const [queryHistory, setQueryHistory] = useState<QueryHistoryEntry[]>([]);
  const [historyTotal, setHistoryTotal] = useState(0);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [bulkDeleteTarget, setBulkDeleteTarget] =
    useState<BulkDeleteTarget | null>(null);
  const [bulkDeleting, setBulkDeleting] = useState(false);
  const [savedVisualizations, setSavedVisualizations] = useState<
    SavedVisualization[]
  >([]);

  const refresh = useCallback(async (): Promise<Dataset[]> => {
    const nextDatasets = await api.datasets();
    setDatasets(nextDatasets);
    return nextDatasets;
  }, []);

  const loadWorkspacePreview = useCallback(
    async (tableName: string, force = false): Promise<void> => {
      if (!tableName) return;

      const currentRequest = force
        ? undefined
        : workspacePreviewRequests.current.get(tableName);
      const requestId = currentRequest?.id ?? ++workspacePreviewRequestId.current;
      const request =
        currentRequest?.promise ?? api.preview(tableName, 0, 10);
      if (!currentRequest) {
        workspacePreviewRequests.current.set(tableName, {
          id: requestId,
          promise: request,
        });
      }

      if (activeTableRef.current === tableName) {
        setWorkspacePreview(null);
        setWorkspacePreviewing(tableName);
        setWorkspacePreviewError("");
      }

      try {
        const nextPreview = await request;
        if (
          activeTableRef.current === tableName &&
          workspacePreviewRequests.current.get(tableName)?.id === requestId
        ) {
          setWorkspacePreview(nextPreview);
        }
      } catch (cause) {
        if (
          activeTableRef.current === tableName &&
          workspacePreviewRequests.current.get(tableName)?.id === requestId
        ) {
          setWorkspacePreviewError(
            cause instanceof Error ? cause.message : "Could not load dataset preview.",
          );
        }
        throw cause;
      } finally {
        if (workspacePreviewRequests.current.get(tableName)?.id === requestId) {
          workspacePreviewRequests.current.delete(tableName);
          if (activeTableRef.current === tableName) {
            setWorkspacePreviewing("");
          }
        }
      }
    },
    [],
  );

  useEffect(() => {
    api.health()
      .then(() => setApiStatus("online"))
      .catch(() => setApiStatus("offline"));
    refresh()
      .catch((cause: unknown) => {
        setError(cause instanceof Error ? cause.message : "Could not load datasets.");
      })
      .finally(() => setLoadingDatasets(false));
  }, [refresh]);

  useEffect(() => {
    if (loadingDatasets) return;
    if (datasets.length === 0) {
      activeTableRef.current = "";
      if (activeTable) setActiveTable("");
      window.localStorage.removeItem(ACTIVE_DATASET_KEY);
      return;
    }

    if (!datasets.some((dataset) => dataset.table_name === activeTable)) {
      const firstTable = datasets[0].table_name;
      activeTableRef.current = firstTable;
      setActiveTable(firstTable);
      return;
    }
    activeTableRef.current = activeTable;
    window.localStorage.setItem(ACTIVE_DATASET_KEY, activeTable);
  }, [activeTable, datasets, loadingDatasets]);

  useEffect(() => {
    if (loadingDatasets) return;
    if (!activeTable) {
      setWorkspacePreview(null);
      setWorkspacePreviewing("");
      setWorkspacePreviewError("");
      return;
    }
    if (!datasets.some((dataset) => dataset.table_name === activeTable)) return;
    void loadWorkspacePreview(activeTable).catch(() => undefined);
  }, [activeTable, loadWorkspacePreview, loadingDatasets]);

  useEffect(() => {
    if (activePage === "Query History" || activePage === "Settings") {
      setError("");
      setLoadingHistory(true);
      api.history()
        .then((history) => {
          setQueryHistory(history.items);
          setHistoryTotal(history.total);
        })
        .catch((cause: unknown) => {
          setError(cause instanceof Error ? cause.message : "Could not load query history.");
        })
        .finally(() => setLoadingHistory(false));
    }
    if (activePage === "Visualizations") {
      setError("");
      api.savedVisualizations()
        .then(setSavedVisualizations)
        .catch((cause: unknown) => {
          setError(cause instanceof Error ? cause.message : "Could not load saved visualizations.");
        });
    }
  }, [activePage]);

  async function handleUpload(event: ChangeEvent<HTMLInputElement>) {
    const files = Array.from(event.target.files ?? []);
    event.target.value = "";
    if (files.length === 0) return;

    setUploading(true);
    setUploadProgress(0);
    setError("");
    setMessage("");
    let uploadCompleted = false;
    try {
      const result = await api.upload(files, setUploadProgress);
      uploadCompleted = true;
      const newlyUploaded = result.datasets[result.datasets.length - 1];
      if (newlyUploaded) {
        setDatasets((current) => [
          ...current.filter(
            (dataset) =>
              !result.datasets.some(
                (uploaded) => uploaded.table_name === dataset.table_name,
              ),
          ),
          ...result.datasets,
        ]);
        activeTableRef.current = newlyUploaded.table_name;
        setActiveTable(newlyUploaded.table_name);
        window.localStorage.setItem(ACTIVE_DATASET_KEY, newlyUploaded.table_name);
      }
      const failureSummary = result.errors
        .map((item) => `${item.filename}: ${item.message}`)
        .join(" ");
      setMessage(
        `Imported ${result.datasets.length} dataset${result.datasets.length === 1 ? "" : "s"}.`,
      );
      if (failureSummary) setError(failureSummary);
      await refresh();
    } catch (cause) {
      const causeMessage =
        cause instanceof Error ? cause.message : "an unexpected error occurred";
      setError(
        uploadCompleted
          ? `Upload completed, but workspace datasets could not refresh: ${causeMessage}`
          : causeMessage,
      );
    } finally {
      setUploading(false);
      setUploadProgress(0);
    }
  }

  async function handleDelete(dataset: Dataset) {
    setError("");
    setMessage("");
    try {
      setDeletionPreview(await api.previewDatasetDeletion(dataset.table_name));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not preview dataset removal.");
    }
  }

  async function handleAddRow(
    dataset: Dataset,
    values: Record<string, unknown>,
  ) {
    setError("");
    setMessage("");
    const updatedDataset = await api.insertDatasetRow(dataset.table_name, values);
    await refreshAfterRowMutation(updatedDataset, "A row was added");
  }

  async function handleUpdateRow(
    dataset: Dataset,
    rowId: number,
    values: Record<string, unknown>,
  ) {
    setError("");
    setMessage("");
    const updatedDataset = await api.updateDatasetRow(
      dataset.table_name,
      rowId,
      values,
    );
    await refreshAfterRowMutation(updatedDataset, "Row updated");
  }

  async function handleDeleteRow(dataset: Dataset, rowId: number) {
    setError("");
    setMessage("");
    const updatedDataset = await api.deleteDatasetRow(
      dataset.table_name,
      rowId,
    );
    await refreshAfterRowMutation(updatedDataset, "Row deleted");
  }

  async function refreshAfterRowMutation(
    updatedDataset: Dataset,
    successMessage: string,
  ) {
    setDatasets((current) =>
      current.map((item) =>
        item.table_name === updatedDataset.table_name ? updatedDataset : item,
      ),
    );
    setMessage(`${successMessage} in ${updatedDataset.source_name}.`);

    try {
      if (activeTableRef.current === updatedDataset.table_name) {
        await loadWorkspacePreview(updatedDataset.table_name, true);
      }
      if (preview?.table_name === updatedDataset.table_name) {
        const lastOffset =
          Math.floor(Math.max(0, updatedDataset.row_count - 1) / preview.limit) *
          preview.limit;
        setPreview(
          await api.preview(
            updatedDataset.table_name,
            Math.min(preview.offset, lastOffset),
            preview.limit,
          ),
        );
      }
    } catch (cause) {
      const causeMessage =
        cause instanceof Error ? cause.message : "the refresh request failed";
      setError(`The row change succeeded, but its preview could not refresh: ${causeMessage}`);
    }
  }

  async function handleConfirmDelete() {
    if (!deletionPreview) return;
    setDeleting(true);
    setError("");
    setMessage("");
    try {
      await api.deleteDataset(
        deletionPreview.dataset.table_name,
        deletionPreview.confirmation_token,
      );
      if (preview?.table_name === deletionPreview.dataset.table_name) setPreview(null);
      setDeletionPreview(null);
      await refresh();
      setMessage(`${deletionPreview.dataset.source_name} was removed.`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not remove dataset.");
      setDeletionPreview(null);
    } finally {
      setDeleting(false);
    }
  }

  async function handleConfirmMutation() {
    if (!queryResult?.requires_confirmation || confirmingMutation) return;
    setConfirmingMutation(true);
    setError("");
    let confirmed: QueryResponse;
    try {
      confirmed = await api.confirmMutation(queryResult.confirmation_token);
    } catch (cause) {
      const message =
        cause instanceof Error ? cause.message : "Could not confirm the operation.";
      setQueryResult((current) =>
        current
          ? {
              ...current,
              status: "error",
              error: message,
              requires_confirmation: false,
              confirmation_token: "",
            }
          : current,
      );
      setConfirmingMutation(false);
      return;
    }
    setQueryResult((current) =>
      current
        ? {
            ...current,
            ...confirmed,
            question: current.question,
            explanation: current.explanation,
            relationships: current.relationships,
          }
        : confirmed,
    );
    const affectedTable = confirmed.affected_table;
    if (
      affectedTable &&
      activeTableRef.current === affectedTable
    ) {
      setWorkspacePreview(null);
      setWorkspacePreviewing(affectedTable);
      setWorkspacePreviewError("");
    }
    if (affectedTable && preview?.table_name === affectedTable) {
      setPreview(null);
    }
    try {
      const currentDatasets = await refresh();
      if (
        confirmed.operation_type === "drop_table" &&
        activeTableRef.current === affectedTable
      ) {
        activeTableRef.current = "";
        setActiveTable("");
        window.localStorage.removeItem(ACTIVE_DATASET_KEY);
      }
      if (
        confirmed.operation_type === "create_table" &&
        currentDatasets.some((dataset) => dataset.table_name === affectedTable)
      ) {
        activeTableRef.current = affectedTable;
        setActiveTable(affectedTable);
        window.localStorage.setItem(ACTIVE_DATASET_KEY, affectedTable);
      }
      if (affectedTable && activeTableRef.current === affectedTable) {
        await loadWorkspacePreview(affectedTable, true);
      }
      if (affectedTable && preview?.table_name === affectedTable) {
        const dataset = currentDatasets.find(
          (item) => item.table_name === affectedTable,
        );
        if (dataset) {
          const lastPageOffset =
            Math.floor(Math.max(0, dataset.row_count - 1) / preview.limit) *
            preview.limit;
          const nextPreview = await api.preview(
            affectedTable,
            Math.min(preview.offset, lastPageOffset),
          );
          setPreview((current) =>
            current === null || current.table_name === affectedTable
              ? nextPreview
              : current,
          );
        }
      }
    } catch (cause) {
      const refreshError =
        cause instanceof Error
          ? cause.message
          : "the refresh request failed";
      setError(`Operation confirmed, but workspace data could not refresh: ${refreshError}`);
      if (affectedTable && activeTableRef.current === affectedTable) {
        setWorkspacePreviewing("");
        setWorkspacePreviewError(
          `The dataset changed, but its preview could not refresh: ${refreshError}`,
        );
      }
    } finally {
      setConfirmingMutation(false);
    }
  }

  function cancelMutationPreview() {
    setQueryResult(null);
    setMessage("Operation cancelled. No changes were made.");
  }

  async function handlePreviewMaterialization() {
    if (
      !queryResult ||
      queryResult.status !== "executed" ||
      queryResult.operation_type !== "select" ||
      queryResult.relationships.length === 0 ||
      materializing
    ) {
      return;
    }
    setError("");
    setMessage("");
    setMaterializationPreview(null);
    setMaterializing(true);
    try {
      setMaterializationPreview(
        await api.previewQueryMaterialization(
          queryResult.query_id,
          "joined_data",
        ),
      );
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "Could not preview the joined dataset.",
      );
    } finally {
      setMaterializing(false);
    }
  }

  async function handleConfirmMaterialization() {
    if (!materializationPreview || materializing) return;
    const pending = materializationPreview;
    setError("");
    setMessage("");
    setMaterializing(true);
    let dataset: Dataset;
    try {
      dataset = await api.confirmQueryMaterialization(
        pending.confirmation_token,
      );
      setMaterializationPreview(null);
      setQueryResult(null);
      setPreview(null);
    } catch (cause) {
      setMaterializationPreview(null);
      setError(
        cause instanceof Error
          ? cause.message
          : "Could not materialize the joined dataset.",
      );
      setMaterializing(false);
      return;
    }

    setActiveTable(dataset.table_name);
    activeTableRef.current = dataset.table_name;
    window.localStorage.setItem(ACTIVE_DATASET_KEY, dataset.table_name);
    try {
      const currentDatasets = await refresh();
      const registeredDataset = currentDatasets.find(
        (item) => item.table_name === dataset.table_name,
      );
      if (!registeredDataset) {
        throw new Error(
          "The joined dataset was created but is missing from the workspace list.",
        );
      }
      setPreview(await api.preview(dataset.table_name));
      setMessage(
        `${dataset.source_name} is now an editable dataset. Its current rows can be downloaded from its preview.`,
      );
      setActivePage("Datasets");
    } catch (cause) {
      setError(
        cause instanceof Error
          ? `The joined dataset was created, but its preview could not refresh: ${cause.message}`
          : "The joined dataset was created, but its preview could not refresh.",
      );
      try {
        await refresh();
      } catch (refreshCause) {
        const refreshMessage =
          refreshCause instanceof Error
            ? refreshCause.message
            : "the refresh request failed";
        setError(
          `The joined dataset was created, but workspace data could not refresh: ${refreshMessage}`,
        );
      }
      setActivePage("Datasets");
    } finally {
      setMaterializing(false);
    }
  }

  function cancelMaterializationPreview() {
    setMaterializationPreview(null);
  }

  function cancelDeletePreview() {
    setDeletionPreview(null);
  }

  async function handlePreview(dataset: Dataset) {
    setPreviewing(dataset.table_name);
    setError("");
    try {
      setPreview(await api.preview(dataset.table_name));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not preview dataset.");
    } finally {
      setPreviewing("");
    }
  }

  async function handleDownload(
    dataset: DatasetPreview,
    format: "csv" | "xlsx",
  ) {
    setDownloadingTable(dataset.table_name);
    setError("");
    setMessage("");
    try {
      const blob = await api.downloadDataset(dataset.table_name, format);
      const url = window.URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      const baseName = dataset.source_name.replace(/\.[^.]+$/, "");
      anchor.href = url;
      anchor.download = `${baseName}-updated.${format}`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => window.URL.revokeObjectURL(url), 1000);
      setMessage(`${dataset.source_name} was downloaded as ${format.toUpperCase()}.`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not download dataset.");
    } finally {
      setDownloadingTable("");
    }
  }

  async function runQuery(text: string): Promise<boolean> {
    if (!text.trim() || asking || materializing) return false;
    setAsking(true);
    setError("");
    setQueryResult(null);
    setMaterializationPreview(null);
    setMessage("");
    try {
      const result = await api.query(text, activeTable || undefined);
      setQueryResult(result);
      return true;
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not run the query.");
      return false;
    } finally {
      setAsking(false);
    }
  }

  async function handleConfirmFuzzyMatch(
    filterIndex: number,
    selectedValue: string,
  ) {
    if (
      !queryResult ||
      queryResult.status !== "suggestions_required" ||
      asking
    ) {
      return;
    }
    setAsking(true);
    setError("");
    setMessage("");
    try {
      setQueryResult(
        await api.confirmFuzzyMatch(
          queryResult.query_id,
          filterIndex,
          selectedValue,
        ),
      );
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : "Could not run the corrected query.",
      );
    } finally {
      setAsking(false);
    }
  }

  function handleKeepOriginalQuery() {
    setQueryResult((current) =>
      current
        ? { ...current, status: "executed", suggestions: [] }
        : current,
    );
    setMessage("Kept the original query. No matching rows were found.");
  }

  async function handleAsk(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await runQuery(question);
  }

  async function handleSubmitClarification(
    event: React.FormEvent<HTMLFormElement>,
  ) {
    event.preventDefault();
    if (!queryResult || !clarification.trim() || asking) return;
    const previousResult = queryResult;
    const combinedQuestion =
      `Original request: ${queryResult.question}\n` +
      `Clarification: ${clarification.trim()}`;
    if (await runQuery(combinedQuestion)) {
      setClarification("");
    } else {
      setQueryResult(previousResult);
    }
  }

  function handleActiveDatasetChange(tableName: string) {
    activeTableRef.current = tableName;
    setActiveTable(tableName);
    window.localStorage.setItem(ACTIVE_DATASET_KEY, tableName);
    setQueryResult(null);
    setMaterializationPreview(null);
    setClarification("");
  }

  async function handleSaveVisualization(
    visualization: Parameters<typeof api.saveVisualization>[0],
  ) {
    const saved = await api.saveVisualization(visualization);
    setSavedVisualizations((current) => [saved, ...current]);
  }

  async function handleDeleteVisualization(visualizationId: string) {
    await api.deleteVisualization(visualizationId);
    setSavedVisualizations((current) =>
      current.filter((item) => item.visualization_id !== visualizationId),
    );
  }

  async function handleConfirmBulkDelete() {
    if (!bulkDeleteTarget || bulkDeleting) return;
    setBulkDeleting(true);
    setError("");
    setMessage("");
    try {
      if (bulkDeleteTarget === "queries") {
        const result = await api.deleteAllQueries();
        setQueryHistory([]);
        setHistoryTotal(0);
        setSavedVisualizations([]);
        setQueryResult(null);
        setMaterializationPreview(null);
        setMessage(
          `Deleted ${result.deleted_queries} quer${result.deleted_queries === 1 ? "y" : "ies"} and ${result.deleted_visualizations} saved visualization${result.deleted_visualizations === 1 ? "" : "s"}.`,
        );
      } else {
        const result = await api.deleteAllDatasets();
        setDatasets([]);
        setActiveTable("");
        activeTableRef.current = "";
        window.localStorage.removeItem(ACTIVE_DATASET_KEY);
        setPreview(null);
        setDeletionPreview(null);
        setWorkspacePreview(null);
        setWorkspacePreviewing("");
        setWorkspacePreviewError("");
        setQueryResult(null);
        setMaterializationPreview(null);
        setMessage(
          `Deleted ${result.deleted_count} dataset${result.deleted_count === 1 ? "" : "s"}.`,
        );
      }
      setBulkDeleteTarget(null);
    } catch (cause) {
      setError(
        cause instanceof Error
          ? cause.message
          : `Could not delete all ${bulkDeleteTarget}.`,
      );
    } finally {
      setBulkDeleting(false);
    }
  }

  function showHistoryResult(entry: QueryHistoryEntry) {
    setQuestion(entry.question);
    setQueryResult({
      ...entry,
      status:
        entry.status === "suggestions_required" ? "executed" : entry.status,
      clarification_question: "",
      confirmation_token: "",
      requires_confirmation: false,
      large_mutation: false,
      suggestions: [],
      relationships: [],
      affected_table: "",
    });
    setActivePage("Query Workspace");
  }

  function reaskHistoryQuestion(entry: QueryHistoryEntry) {
    setQuestion(entry.question);
    setQueryResult(null);
    setActivePage("Query Workspace");
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">Q</div>
          <div>
            <strong>QueryPilot AI</strong>
            <span>Data Intelligence</span>
          </div>
        </div>
        <nav aria-label="Main navigation">
          {navigation.map((item) => (
            <button
              key={item}
              className={activePage === item ? "nav-item active" : "nav-item"}
              onClick={() => setActivePage(item)}
            >
              {item}
            </button>
          ))}
        </nav>
        <div className="sidebar-status">
          <span className={`status-dot ${apiStatus}`} />
          API {apiStatus}
        </div>
      </aside>

      <main className="main-content">
        <header className="topbar">
          <div>
            <p className="eyebrow">WORKSPACE / {workspaceId.slice(0, 8).toUpperCase()}</p>
            <h1>{activePage}</h1>
          </div>
          <div className="topbar-actions">
            <ThemeToggle />
            <button className="icon-button" aria-label="Notifications">N</button>
          </div>
        </header>

        {activePage === "Query Workspace" ? (
          <QueryWorkspace
            datasets={datasets}
            activeTable={activeTable}
            uploading={uploading}
            uploadProgress={uploadProgress}
            message={message}
            question={question}
            clarification={clarification}
            asking={asking}
            error={error}
            preview={workspacePreview}
            previewing={workspacePreviewing}
            previewError={workspacePreviewError}
            result={queryResult}
            materializationPreview={materializationPreview}
            materializing={materializing}
            confirmingMutation={confirmingMutation}
            onQuestionChange={setQuestion}
            onUpload={handleUpload}
            onActiveTableChange={handleActiveDatasetChange}
            onClarificationChange={setClarification}
            onSubmit={handleAsk}
            onSubmitClarification={handleSubmitClarification}
            onConfirmFuzzyMatch={handleConfirmFuzzyMatch}
            onKeepOriginalQuery={handleKeepOriginalQuery}
            onConfirmMutation={handleConfirmMutation}
            onCancelMutation={cancelMutationPreview}
            onDownload={handleDownload}
            downloadingTable={downloadingTable}
            onAddRow={handleAddRow}
            onUpdateRow={handleUpdateRow}
            onDeleteRow={handleDeleteRow}
            onPreviewMaterialization={handlePreviewMaterialization}
            onConfirmMaterialization={handleConfirmMaterialization}
            onCancelMaterialization={cancelMaterializationPreview}
          />
        ) : activePage === "Datasets" ? (
          <DatasetManagerView
            datasets={datasets}
            loading={loadingDatasets}
            uploading={uploading}
            uploadProgress={uploadProgress}
            message={message}
            error={error}
            preview={preview}
            previewing={previewing}
            deletionPreview={deletionPreview}
            deleting={deleting}
            onUpload={handleUpload}
            onDelete={handleDelete}
            onAddRow={handleAddRow}
            onUpdateRow={handleUpdateRow}
            onDeleteRow={handleDeleteRow}
            onPreview={handlePreview}
            onDownload={handleDownload}
            downloadingTable={downloadingTable}
            onConfirmDelete={handleConfirmDelete}
            onClosePreview={() => setPreview(null)}
            onCancelDelete={cancelDeletePreview}
          />
        ) : activePage === "Visualizations" ? (
          <Suspense fallback={<div className="dataset-empty">Loading charts...</div>}>
            <VisualizationStudio
              result={queryResult}
              savedVisualizations={savedVisualizations}
              onOpenQuery={() => setActivePage("Query Workspace")}
              onSave={handleSaveVisualization}
              onDelete={handleDeleteVisualization}
            />
          </Suspense>
        ) : activePage === "Query History" ? (
          <QueryHistoryView
            items={queryHistory}
            total={historyTotal}
            loading={loadingHistory}
            error={error}
            onViewResult={showHistoryResult}
            onReask={reaskHistoryQuestion}
          />
        ) : activePage === "Settings" ? (
          <SettingsView
            datasetCount={datasets.length}
            queryCount={historyTotal}
            loading={loadingDatasets || loadingHistory}
            busy={
              bulkDeleting ||
              uploading ||
              asking ||
              confirmingMutation ||
              materializing
            }
            message={message}
            error={error}
            onDeleteQueries={() => {
              setError("");
              setMessage("");
              setBulkDeleteTarget("queries");
            }}
            onDeleteDatasets={() => {
              setError("");
              setMessage("");
              setBulkDeleteTarget("datasets");
            }}
          />
        ) : activePage === "API Documentation" ? (
          <ApiDocumentation />
        ) : (
          <section className="placeholder-card">
            <h2>{activePage}</h2>
            <p>This feature will be implemented in a later phase.</p>
          </section>
        )}
        {bulkDeleteTarget && (
          <div className="confirmation-backdrop">
            <section
              className="confirmation-dialog settings-confirmation-dialog"
              role="dialog"
              aria-modal="true"
              aria-labelledby="bulk-delete-confirmation-title"
            >
              <h2 id="bulk-delete-confirmation-title">
                {bulkDeleteTarget === "queries"
                  ? "Delete all saved queries?"
                  : "Delete all datasets?"}
              </h2>
              <p>
                {bulkDeleteTarget === "queries"
                  ? `This permanently deletes ${historyTotal} saved quer${historyTotal === 1 ? "y" : "ies"} and all saved visualizations linked to them.`
                  : `This permanently deletes ${datasets.length} dataset${datasets.length === 1 ? "" : "s"} and all their rows from this workspace.`}{" "}
                This cannot be undone.
              </p>
              {error && (
                <div className="notice failure" role="alert">
                  {error}
                </div>
              )}
              <div className="confirmation-actions">
                <button
                  className="small-button"
                  disabled={bulkDeleting}
                  onClick={() => setBulkDeleteTarget(null)}
                >
                  Cancel
                </button>
                <button
                  className="small-button danger"
                  disabled={bulkDeleting}
                  onClick={() => void handleConfirmBulkDelete()}
                >
                  {bulkDeleting ? "Deleting..." : "Delete permanently"}
                </button>
              </div>
            </section>
          </div>
        )}
      </main>
    </div>
  );
}

function SettingsView({
  datasetCount,
  queryCount,
  loading,
  busy,
  message,
  error,
  onDeleteQueries,
  onDeleteDatasets,
}: {
  datasetCount: number;
  queryCount: number;
  loading: boolean;
  busy: boolean;
  message: string;
  error: string;
  onDeleteQueries: () => void;
  onDeleteDatasets: () => void;
}) {
  return (
    <section className="settings-page">
      <div className="dataset-heading">
        <div>
          <h2>Workspace settings</h2>
          <p>Manage saved queries and datasets for this workspace.</p>
        </div>
      </div>
      {error && <div className="notice failure" role="alert">{error}</div>}
      {message && <div className="notice success" role="status">{message}</div>}
      <div className="settings-grid">
        <article className="settings-card">
          <span className="settings-label">QUERY HISTORY</span>
          <h3>Delete all queries</h3>
          <p>
            Permanently remove saved query history and its linked saved
            visualizations. Your datasets will not be affected.
          </p>
          <span className="settings-count">
            {loading ? "Loading..." : `${queryCount} saved quer${queryCount === 1 ? "y" : "ies"}`}
          </span>
          <button
            className="small-button danger"
            disabled={loading || busy}
            onClick={onDeleteQueries}
          >
            Delete all queries
          </button>
        </article>
        <article className="settings-card">
          <span className="settings-label">DATASETS</span>
          <h3>Delete all datasets</h3>
          <p>
            Permanently remove every dataset and its rows from this workspace.
            Saved query history will remain.
          </p>
          <span className="settings-count">
            {loading ? "Loading..." : `${datasetCount} dataset${datasetCount === 1 ? "" : "s"}`}
          </span>
          <button
            className="small-button danger"
            disabled={loading || busy}
            onClick={onDeleteDatasets}
          >
            Delete all datasets
          </button>
        </article>
      </div>
    </section>
  );
}

function QueryHistoryView({
  items,
  total,
  loading,
  error,
  onViewResult,
  onReask,
}: {
  items: QueryHistoryEntry[];
  total: number;
  loading: boolean;
  error: string;
  onViewResult: (entry: QueryHistoryEntry) => void;
  onReask: (entry: QueryHistoryEntry) => void;
}) {
  return (
    <section className="history-page">
      <div className="dataset-heading">
        <div>
          <h2>Query History</h2>
          <p>{total} saved quer{total === 1 ? "y" : "ies"} in this workspace.</p>
        </div>
      </div>
      {error && <div className="notice failure" role="alert">{error}</div>}
      {loading ? (
        <div className="dataset-empty">Loading query history...</div>
      ) : items.length === 0 ? (
        <div className="dataset-empty">
          <strong>No query history yet</strong>
          <span>Queries and their results are saved automatically.</span>
        </div>
      ) : (
        <div className="history-list">
          {items.map((entry) => (
            <article className="history-item detailed" key={entry.query_id}>
              <div className="history-item-content">
                <strong>{entry.question}</strong>
                <span>
                  {entry.operation_type.replace("_", " ")} ·{" "}
                  {new Date(entry.created_at).toLocaleString()} ·{" "}
                  {entry.row_count} rows
                </span>
                {entry.sql && <code>{entry.sql}</code>}
                {entry.error && <span className="history-error">{entry.error}</span>}
              </div>
              <div className="history-item-actions">
                <span className={`query-status ${entry.status}`}>
                  {entry.status.replaceAll("_", " ")}
                </span>
                <button
                  className="small-button"
                  disabled={entry.status !== "executed"}
                  onClick={() => onViewResult(entry)}
                >
                  View result
                </button>
                <button className="small-button" onClick={() => onReask(entry)}>
                  Ask again
                </button>
              </div>
            </article>
          ))}
        </div>
      )}
    </section>
  );
}

interface DatasetManagerViewProps {
  datasets: Dataset[];
  loading: boolean;
  uploading: boolean;
  uploadProgress: number;
  message: string;
  error: string;
  preview: DatasetPreview | null;
  previewing: string;
  deletionPreview: DatasetDeletionPreview | null;
  deleting: boolean;
  onUpload: (event: ChangeEvent<HTMLInputElement>) => void;
  onDelete: (dataset: Dataset) => void;
  onAddRow: (
    dataset: Dataset,
    values: Record<string, unknown>,
  ) => Promise<void>;
  onUpdateRow: (
    dataset: Dataset,
    rowId: number,
    values: Record<string, unknown>,
  ) => Promise<void>;
  onDeleteRow: (dataset: Dataset, rowId: number) => Promise<void>;
  onPreview: (dataset: Dataset) => void;
  onDownload: (
    dataset: DatasetPreview,
    format: "csv" | "xlsx",
  ) => void;
  downloadingTable: string;
  onConfirmDelete: () => void;
  onCancelDelete: () => void;
  onClosePreview: () => void;
}

function DatasetManagerView({
  datasets,
  loading,
  uploading,
  uploadProgress,
  message,
  error,
  preview,
  previewing,
  deletionPreview,
  deleting,
  onUpload,
  onDelete,
  onAddRow,
  onUpdateRow,
  onDeleteRow,
  onPreview,
  onDownload,
  downloadingTable,
  onConfirmDelete,
  onCancelDelete,
  onClosePreview,
}: DatasetManagerViewProps) {
  const [rowEntryDataset, setRowEntryDataset] = useState<Dataset | null>(null);

  // Close the centered preview with the Escape key
  useEffect(() => {
    if (!preview) return;
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") onClosePreview();
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [preview, onClosePreview]);

  return (
    <section className="dataset-page">
      <div className="dataset-heading">
        <div>
          <h2>Datasets</h2>
          <p>Upload files to create queryable tables in this workspace.</p>
        </div>
        <label className={`upload-button ${uploading ? "disabled" : ""}`}>
          {uploading ? "Uploading..." : "Upload files"}
          <input
            type="file"
            accept=".csv,.xlsx,.xls,.parquet"
            multiple
            disabled={uploading}
            onChange={onUpload}
          />
        </label>
      </div>
      <p className="upload-hint">CSV, XLSX, XLS, or Parquet. Maximum 100 MB per file.</p>
      {uploading && (
        <div className="upload-progress-wrap">
          <progress aria-label="Dataset upload progress" value={uploadProgress} max="100" />
          <span>{uploadProgress}%</span>
        </div>
      )}
      {message && <div className="notice success" role="status">{message}</div>}
      {error && <div className="notice failure" role="alert">{error}</div>}

      {loading ? (
        <div className="dataset-empty">Loading datasets...</div>
      ) : datasets.length === 0 ? (
        <div className="dataset-empty">
          <strong>No datasets yet</strong>
          <span>Choose one or more files to create your first tables.</span>
        </div>
      ) : (
        <div className="dataset-list">
          {datasets.map((dataset) => (
            <article className="dataset-card" key={dataset.table_name}>
              <div className="dataset-card-main">
                <div className="dataset-file-icon">{dataset.file_format}</div>
                <div className="dataset-summary">
                  <strong>{dataset.source_name}</strong>
                  <span>Table: <code>{dataset.table_name}</code></span>
                  <span>
                    {dataset.row_count.toLocaleString()} rows · {dataset.column_count} columns
                  </span>
                  {dataset.file_format === "JOINED" &&
                    dataset.source_tables.length > 0 && (
                    <span>
                      Joined from:{" "}
                      {dataset.source_tables
                        .map(
                          (tableName) =>
                            datasets.find((item) => item.table_name === tableName)
                              ?.source_name ?? tableName,
                        )
                        .join(", ")}
                    </span>
                  )}
                </div>
                <div className="dataset-actions">
                  <button
                    className="small-button"
                    onClick={() => {
                      setRowEntryDataset(dataset);
                    }}
                  >
                    Add row
                  </button>
                  <button
                    className="small-button"
                    disabled={previewing === dataset.table_name}
                    onClick={() => onPreview(dataset)}
                  >
                    {previewing === dataset.table_name ? "Loading..." : "Preview"}
                  </button>
                  <button className="small-button danger" onClick={() => onDelete(dataset)}>
                    Remove
                  </button>
                </div>
              </div>
              <div className="column-list">
                {dataset.columns.map((column) => (
                  <span key={column.name}>
                    {column.name}<i>{column.type}</i>
                  </span>
                ))}
              </div>
              <time className="uploaded-time">
                Uploaded {new Date(dataset.uploaded_at).toLocaleString()}
              </time>
            </article>
          ))}
        </div>
      )}

      {preview && (
        <div className="confirmation-backdrop" onClick={onClosePreview}>
          <section
            className="confirmation-dialog preview-dialog"
            role="dialog"
            aria-modal="true"
            aria-label="Dataset preview"
            onClick={(event) => event.stopPropagation()}
          >
            <button
              type="button"
              className="icon-button preview-dialog-close"
              aria-label="Close preview"
              onClick={onClosePreview}
            >
              ✕
            </button>
            <PreviewTable
              preview={preview}
              downloading={downloadingTable === preview.table_name}
              onDownload={onDownload}
              onUpdateRow={onUpdateRow}
              onDeleteRow={onDeleteRow}
            />
          </section>
        </div>
      )}
      {rowEntryDataset && (
        <DatasetRowEntryDialog
          dataset={rowEntryDataset}
          mode="add"
          onSave={onAddRow}
          onClose={() => setRowEntryDataset(null)}
        />
      )}
      {deletionPreview && (
        <div className="confirmation-backdrop">
          <section
            className="confirmation-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="delete-confirmation-title"
          >
            <h2 id="delete-confirmation-title">Confirm dataset removal</h2>
            <p>
              Remove <strong>{deletionPreview.dataset.source_name}</strong> and its
              entire table ({deletionPreview.dataset.row_count.toLocaleString()} rows)?
              This cannot be undone. The preview below shows up to 20 rows.
            </p>
            {deletionPreview.rows.length === 0 ? (
              <div className="dataset-empty compact">This dataset has no rows.</div>
            ) : (
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      {deletionPreview.dataset.columns.map((column) => (
                        <th key={column.name}>{column.name}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {deletionPreview.rows.map((row, index) => (
                      <tr key={index}>
                        {deletionPreview.dataset.columns.map((column) => (
                          <td key={column.name}>{formatCell(row[column.name])}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <div className="confirmation-actions">
              <button
                className="small-button"
                disabled={deleting}
                onClick={onCancelDelete}
              >
                Cancel
              </button>
              <button
                className="small-button danger"
                disabled={deleting}
                onClick={onConfirmDelete}
              >
                {deleting ? "Removing..." : "Remove permanently"}
              </button>
            </div>
          </section>
        </div>
      )}
    </section>
  );
}

function PreviewTable({
  preview,
  downloading,
  onDownload,
  onUpdateRow,
  onDeleteRow,
}: {
  preview: DatasetPreview;
  downloading: boolean;
  onDownload: (dataset: DatasetPreview, format: "csv" | "xlsx") => void;
  onUpdateRow: (
    dataset: Dataset,
    rowId: number,
    values: Record<string, unknown>,
  ) => Promise<void>;
  onDeleteRow: (dataset: Dataset, rowId: number) => Promise<void>;
}) {
  const [format, setFormat] = useState<"csv" | "xlsx">("csv");
  const canMutateRows =
    preview.row_ids !== null && preview.row_ids.length === preview.rows.length;

  return (
    <section className="preview-panel">
      <div className="preview-heading">
        <div>
          <h3>Preview: {preview.source_name}</h3>
          <span>Showing {preview.rows.length} of {preview.row_count.toLocaleString()} rows</span>
        </div>
        <div className="download-actions">
          <label>
            <span className="visually-hidden">Dataset export format</span>
            <select
              aria-label="Dataset export format"
              value={format}
              onChange={(event) =>
                setFormat(event.target.value as "csv" | "xlsx")
              }
            >
              <option value="csv">CSV</option>
              <option value="xlsx">Excel</option>
            </select>
          </label>
          <button
            type="button"
            className="small-button"
            disabled={downloading}
            onClick={() => onDownload(preview, format)}
          >
            {downloading ? "Preparing download..." : "Download Dataset"}
          </button>
        </div>
      </div>
      {preview.rows.length === 0 ? (
        <div className="dataset-empty compact">This dataset has no rows.</div>
      ) : (
        <>
          {preview.row_ids === null && (
            <p className="row-actions-unavailable">
              Row actions are unavailable for datasets with a "rowid" column.
            </p>
          )}
          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  {preview.columns.map((column) => <th key={column.name}>{column.name}</th>)}
                  {canMutateRows && <th className="row-actions-column">Actions</th>}
                </tr>
              </thead>
              <tbody>
                {preview.rows.map((row, index) => {
                  const rowId = preview.row_ids?.[index];
                  return (
                    <tr key={rowId ?? index}>
                      {preview.columns.map((column) => (
                        <td key={column.name}>{formatCell(row[column.name])}</td>
                      ))}
                      {canMutateRows && rowId !== undefined && (
                        <td className="row-actions-column">
                          <DatasetRowActions
                            dataset={preview}
                            rowId={rowId}
                            row={row}
                            onUpdateRow={onUpdateRow}
                            onDeleteRow={onDeleteRow}
                          />
                        </td>
                      )}
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}

function DatasetRowEntryDialog({
  dataset,
  mode,
  initialValues,
  onSave,
  onClose,
}: {
  dataset: Dataset;
  mode: "add" | "update";
  initialValues?: Record<string, unknown>;
  onSave: (
    dataset: Dataset,
    values: Record<string, unknown>,
  ) => Promise<void>;
  onClose: () => void;
}) {
  const [rowValues, setRowValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      dataset.columns.map((column) => [
        column.name,
        initialValues?.[column.name] == null
          ? ""
          : typeof initialValues[column.name] === "object"
            ? JSON.stringify(initialValues[column.name])
            : String(initialValues[column.name]),
      ]),
    ),
  );
  const [addingRow, setAddingRow] = useState(false);
  const [error, setError] = useState("");

  async function submitNewRow(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (addingRow) return;
    setAddingRow(true);
    setError("");
    try {
      const values = Object.fromEntries(
        dataset.columns.map((column) => [
          column.name,
          rowValues[column.name] === "" ? null : rowValues[column.name],
        ]),
      );
      await onSave(dataset, values);
      onClose();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not add the row.");
    } finally {
      setAddingRow(false);
    }
  }

  return createPortal(
    <div className="confirmation-backdrop">
      <form
        className="confirmation-dialog row-entry-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="row-entry-title"
        onSubmit={(event) => void submitNewRow(event)}
      >
        <h2 id="row-entry-title">
          {mode === "add" ? "Add a row to" : "Update a row in"}{" "}
          {dataset.source_name}
        </h2>
        <p>Enter a value for each column. Leave a field blank to store NULL.</p>
        <div className="row-entry-fields">
          {dataset.columns.map((column) => (
            <label key={column.name}>
              <span>{column.name}<i>{column.type}</i></span>
              <input
                aria-label={column.name}
                autoComplete="off"
                placeholder="Leave blank for NULL"
                value={rowValues[column.name] ?? ""}
                onChange={(event) =>
                  setRowValues((current) => ({
                    ...current,
                    [column.name]: event.target.value,
                  }))
                }
              />
            </label>
          ))}
        </div>
        {error && <div className="notice failure" role="alert">{error}</div>}
        <div className="confirmation-actions">
          <button
            type="button"
            className="small-button"
            disabled={addingRow}
            onClick={onClose}
          >
            Cancel
          </button>
          <button type="submit" className="small-button" disabled={addingRow}>
            {addingRow ? (mode === "add" ? "Adding..." : "Updating...") : mode === "add" ? "Add row" : "Save changes"}
          </button>
        </div>
      </form>
    </div>,
    document.body,
  );
}

function DatasetRowActions({
  dataset,
  rowId,
  row,
  onUpdateRow,
  onDeleteRow,
}: {
  dataset: Dataset;
  rowId: number;
  row: Record<string, unknown>;
  onUpdateRow: (
    dataset: Dataset,
    rowId: number,
    values: Record<string, unknown>,
  ) => Promise<void>;
  onDeleteRow: (dataset: Dataset, rowId: number) => Promise<void>;
}) {
  const [editing, setEditing] = useState(false);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");

  async function deleteRow() {
    if (deleting) return;
    setDeleting(true);
    setError("");
    try {
      await onDeleteRow(dataset, rowId);
      setConfirmingDelete(false);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not delete the row.");
    } finally {
      setDeleting(false);
    }
  }

  return (
    <>
      <div className="row-actions">
        <button
          type="button"
          className="small-button"
          aria-label={`Update row ${rowId}`}
          onClick={() => setEditing(true)}
        >
          Update
        </button>
        <button
          type="button"
          className="small-button danger"
          aria-label={`Delete row ${rowId}`}
          onClick={() => {
            setError("");
            setConfirmingDelete(true);
          }}
        >
          Delete
        </button>
        {error && <span className="row-action-error" role="alert">{error}</span>}
      </div>
      {editing && (
        <DatasetRowEntryDialog
          dataset={dataset}
          mode="update"
          initialValues={row}
          onSave={(targetDataset, values) =>
            onUpdateRow(targetDataset, rowId, values)
          }
          onClose={() => setEditing(false)}
        />
      )}
      {confirmingDelete &&
        createPortal(
          <div className="confirmation-backdrop">
            <section
              className="confirmation-dialog row-delete-dialog"
              role="dialog"
              aria-modal="true"
              aria-labelledby={`delete-row-title-${rowId}`}
            >
              <h2 id={`delete-row-title-${rowId}`}>Delete this row?</h2>
              <p>This action permanently removes this row from {dataset.source_name}.</p>
              {error && <div className="notice failure" role="alert">{error}</div>}
              <div className="confirmation-actions">
                <button
                  type="button"
                  className="small-button"
                  disabled={deleting}
                  onClick={() => setConfirmingDelete(false)}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  className="small-button danger"
                  disabled={deleting}
                  onClick={() => void deleteRow()}
                >
                  {deleting ? "Deleting..." : "Delete row"}
                </button>
              </div>
            </section>
          </div>,
          document.body,
        )}
    </>
  );
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

interface QueryWorkspaceProps {
  datasets: Dataset[];
  activeTable: string;
  uploading: boolean;
  uploadProgress: number;
  message: string;
  question: string;
  clarification: string;
  asking: boolean;
  error: string;
  preview: DatasetPreview | null;
  previewing: string;
  previewError: string;
  result: QueryResponse | null;
  materializationPreview: DatasetMaterializationPreview | null;
  materializing: boolean;
  confirmingMutation: boolean;
  onQuestionChange: (value: string) => void;
  onUpload: (event: ChangeEvent<HTMLInputElement>) => void;
  onActiveTableChange: (tableName: string) => void;
  onClarificationChange: (value: string) => void;
  onSubmit: (event: React.FormEvent<HTMLFormElement>) => void;
  onSubmitClarification: (
    event: React.FormEvent<HTMLFormElement>,
  ) => void;
  onConfirmFuzzyMatch: (filterIndex: number, selectedValue: string) => void;
  onKeepOriginalQuery: () => void;
  onConfirmMutation: () => void;
  onCancelMutation: () => void;
  onDownload: (
    dataset: DatasetPreview,
    format: "csv" | "xlsx",
  ) => void;
  downloadingTable: string;
  onAddRow: (
    dataset: Dataset,
    values: Record<string, unknown>,
  ) => Promise<void>;
  onUpdateRow: (
    dataset: Dataset,
    rowId: number,
    values: Record<string, unknown>,
  ) => Promise<void>;
  onDeleteRow: (dataset: Dataset, rowId: number) => Promise<void>;
  onPreviewMaterialization: () => void;
  onConfirmMaterialization: () => void;
  onCancelMaterialization: () => void;
}

function QueryWorkspace({
  datasets,
  activeTable,
  uploading,
  uploadProgress,
  message,
  question,
  clarification,
  asking,
  error,
  preview,
  previewing,
  previewError,
  result,
  materializationPreview,
  materializing,
  confirmingMutation,
  onQuestionChange,
  onUpload,
  onActiveTableChange,
  onClarificationChange,
  onSubmit,
  onSubmitClarification,
  onConfirmFuzzyMatch,
  onKeepOriginalQuery,
  onConfirmMutation,
  onCancelMutation,
  onDownload,
  downloadingTable,
  onAddRow,
  onUpdateRow,
  onDeleteRow,
  onPreviewMaterialization,
  onConfirmMaterialization,
  onCancelMaterialization,
}: QueryWorkspaceProps) {
  const [downloadFormat, setDownloadFormat] = useState<"csv" | "xlsx">("csv");
  const [rowEntryDataset, setRowEntryDataset] =
    useState<DatasetPreview | null>(null);
  const queryResultRef = useRef<HTMLDivElement>(null);
  const canMutateRows =
    preview !== null &&
    preview.row_ids !== null &&
    preview.row_ids.length === preview.rows.length;
  useEffect(() => {
    if (result) {
      queryResultRef.current?.scrollIntoView({
        behavior: "smooth",
        block: "start",
      });
    }
  }, [result]);
  const confirmationDialogRequired =
    result?.status === "preview_required" &&
    (result.operation_type === "drop_table" || result.large_mutation);
  const affectedDataset = result
    ? datasets.find((dataset) => dataset.table_name === result.affected_table)
    : undefined;
  const relationshipDatasetLabels = result
    ? Array.from(
        new Set(
          result.relationships.flatMap((relationship) => [
            relationship.left_table,
            relationship.right_table,
          ]),
        ),
      ).map((tableName) => {
        const dataset = datasets.find((item) => item.table_name === tableName);
        return dataset ? `${dataset.source_name} (${tableName})` : tableName;
      })
    : [];

  return (
    <section className="query-page">
      <div className="query-intro">
        <h2>Ask a question about your data</h2>
        <p>
          QueryPilot can query your tables or propose a safe data change. Every
          write is previewed and requires your confirmation.
        </p>
      </div>
      <div className="workspace-controls">
        <div className="dataset-context">
          <label htmlFor="active-dataset">Active dataset</label>
          <DatasetPicker
            id="active-dataset"
            datasets={datasets}
            value={activeTable}
            disabled={asking || confirmingMutation || materializing}
            onChange={onActiveTableChange}
          />
          <div className="query-tables">
            <span>Available tables</span>
            {datasets.map((dataset) => (
              <code key={dataset.table_name}>{dataset.table_name}</code>
            ))}
          </div>
        </div>
        <label className={`upload-button workspace-upload ${uploading ? "disabled" : ""}`}>
          {uploading ? `Uploading... ${uploadProgress}%` : "Upload Dataset"}
          <input
            type="file"
            accept=".csv,.xlsx,.xls,.parquet"
            multiple
            disabled={uploading}
            onChange={onUpload}
          />
        </label>
      </div>
      {uploading && (
        <div className="upload-progress-wrap">
          <progress aria-label="Dataset upload progress" value={uploadProgress} max="100" />
          <span>{uploadProgress}%</span>
        </div>
      )}
      {message && <div className="notice success" role="status">{message}</div>}
      {error && <div className="notice failure" role="alert">{error}</div>}
      <p className="upload-hint">CSV, XLSX, XLS, or Parquet. Workspace upload limits apply.</p>
      <section className="preview-panel workspace-preview" aria-live="polite">
        <div className="preview-heading">
          <div>
            <h3>Dataset preview</h3>
            {preview && (
              <span>
                Showing {preview.rows.length} of {preview.row_count.toLocaleString()} rows
                {" · "}{preview.column_count} columns
              </span>
            )}
          </div>
          {preview && (
            <div className="download-actions">
              {preview.columns.length > 0 && (
                <button
                  type="button"
                  className="small-button"
                  onClick={() => setRowEntryDataset(preview)}
                >
                  Add row
                </button>
              )}
              <label>
                <span className="visually-hidden">Dataset export format</span>
                <select
                  aria-label="Dataset export format"
                  value={downloadFormat}
                  onChange={(event) =>
                    setDownloadFormat(event.target.value as "csv" | "xlsx")
                  }
                >
                  <option value="csv">CSV</option>
                  <option value="xlsx">Excel</option>
                </select>
              </label>
              <button
                type="button"
                className="small-button"
                disabled={downloadingTable === preview.table_name}
                onClick={() => onDownload(preview, downloadFormat)}
              >
                {downloadingTable === preview.table_name
                  ? "Preparing download..."
                  : "Download Dataset"}
              </button>
            </div>
          )}
        </div>
        {previewing ? (
          <div className="dataset-empty compact">Loading dataset preview...</div>
        ) : previewError ? (
          <div className="notice failure" role="alert">{previewError}</div>
        ) : !activeTable ? (
          <div className="dataset-empty compact">Upload a dataset to preview its rows.</div>
        ) : !preview ? (
          <div className="dataset-empty compact">Select a dataset to see its preview.</div>
        ) : preview.columns.length === 0 ? (
          <div className="dataset-empty compact">
            This dataset has no columns or rows.
          </div>
        ) : (
          <>
            {preview.row_ids === null && preview.rows.length > 0 && (
              <p className="row-actions-unavailable">
                Row actions are unavailable for datasets with a "rowid" column.
              </p>
            )}
            <div className="table-scroll">
              <table className="dataset-preview-table">
                <thead>
                  <tr>
                    {preview.columns.map((column) => <th key={column.name}>{column.name}</th>)}
                    {canMutateRows && <th className="row-actions-column">Actions</th>}
                  </tr>
                </thead>
                <tbody>
                  {preview.rows.length === 0 ? (
                    <tr>
                      <td colSpan={preview.columns.length + (canMutateRows ? 1 : 0)}>
                        This dataset has no rows.
                      </td>
                    </tr>
                  ) : (
                    preview.rows.map((row, index) => {
                      const rowId = preview.row_ids?.[index];
                      return (
                        <tr key={rowId ?? index}>
                          {preview.columns.map((column) => (
                            <td key={column.name}>{formatCell(row[column.name])}</td>
                          ))}
                          {canMutateRows && rowId !== undefined && (
                            <td className="row-actions-column">
                              <DatasetRowActions
                                dataset={preview}
                                rowId={rowId}
                                row={row}
                                onUpdateRow={onUpdateRow}
                                onDeleteRow={onDeleteRow}
                              />
                            </td>
                          )}
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </>
        )}
      </section>
      {rowEntryDataset && (
        <DatasetRowEntryDialog
          dataset={rowEntryDataset}
          mode="add"
          onSave={onAddRow}
          onClose={() => setRowEntryDataset(null)}
        />
      )}
      <form className="query-form" onSubmit={onSubmit}>
        <label htmlFor="natural-language-query">ASK QUERY</label>
        <textarea
          id="natural-language-query"
          value={question}
          onChange={(event) => onQuestionChange(event.target.value)}
          onKeyDown={(event) => {
            // Enter sends the question; Shift+Enter inserts a new line
            if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              if (question.trim() && !asking && !materializing) {
                event.currentTarget.form?.requestSubmit();
              }
            }
          }}
          placeholder="For example: Show the first 10 customers"
          maxLength={2000}
          rows={4}
          required
          disabled={asking || materializing}
        />
        <div className="query-form-footer">
          <span>Press Enter to send, Shift+Enter for a new line. Joins are checked against table schemas and actual key values.</span>
          <button
            type="submit"
            className="upload-button"
            disabled={asking || materializing || !question.trim()}
          >
            {asking ? "Running..." : "Run Query"}
          </button>
        </div>
      </form>

      {result && (
        <div className="query-result" ref={queryResultRef}>
          <div className={`query-status ${result.status}`}>
            {result.status.replaceAll("_", " ")}
            {result.execution_time_ms > 0 && ` · ${result.execution_time_ms} ms`}
          </div>
          {result.explanation && (
            <section className="result-section">
              <h3>Explanation</h3>
              <p>{result.explanation}</p>
            </section>
          )}
          {result.clarification_question && (
            <div className="notice">{result.clarification_question}</div>
          )}
          {result.status === "needs_clarification" && (
            <ClarificationInput
              value={clarification}
              submitting={asking}
              onChange={onClarificationChange}
              onSubmit={onSubmitClarification}
            />
          )}
          {result.status === "suggestions_required" &&
            result.suggestions.length > 0 && (
              <FuzzySuggestionPicker
                suggestions={result.suggestions}
                submitting={asking}
                onConfirm={onConfirmFuzzyMatch}
                onKeepOriginal={onKeepOriginalQuery}
              />
            )}
          {result.sql && (
            <section className="result-section">
              <h3>Generated SQL</h3>
              <pre className="sql-block"><code>{result.sql}</code></pre>
            </section>
          )}
          {result.relationships.length > 0 && (
            <section className="result-section">
              <h3>Join relationships</h3>
              <p>Source datasets: {relationshipDatasetLabels.join(", ")}</p>
              <div className="relationship-list">
                {result.relationships.map((relationship, index) => (
                  <div className="relationship-item" key={`${relationship.left_table}-${relationship.left_column}-${index}`}>
                    <strong>
                      {relationship.left_table}.{relationship.left_column}
                      <span> → </span>
                      {relationship.right_table}.{relationship.right_column}
                    </strong>
                    <span>{relationship.join_type.replace("_", " ")} join · {relationship.explanation}</span>
                  </div>
                ))}
              </div>
            </section>
          )}
          {result.error && <div className="notice failure" role="alert">{result.error}</div>}
          {result.status === "preview_required" && (
            <section className="result-section">
              <h3>Preview <span className="subtle">({result.row_count} affected rows)</span></h3>
              {result.operation_type === "drop_table" ? (
                <div className="notice failure">
                  The table <strong>{result.affected_table}</strong> will be permanently deleted.
                </div>
              ) : result.rows.length === 0 ? (
                <div className="dataset-empty compact">
                  {result.operation_type === "create_table"
                    ? "This will create an empty table."
                    : "This operation will not affect any rows."}
                </div>
              ) : (
                <div className="table-scroll">
                  <table>
                    <thead>
                      <tr>{result.columns.map((column) => <th key={column}>{column}</th>)}</tr>
                    </thead>
                    <tbody>
                      {result.rows.map((row, index) => (
                        <tr key={index}>
                          {result.columns.map((column) => (
                            <td key={column}>{formatCell(row[column])}</td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              <p className="confirmation-note">
                {result.operation_type === "drop_table"
                  ? `This permanently deletes ${affectedDataset?.source_name ?? result.affected_table}.`
                  : result.operation_type === "create_table"
                  ? "This will create a new empty table."
                  : result.operation_type === "update" || result.operation_type === "delete"
                    ? "Rows shown are the current values that will be changed or removed."
                    : "Rows shown are the records that will be inserted."}{" "}
                Confirmation expires after five minutes.
              </p>
              {!confirmationDialogRequired && (
                <div className="confirmation-actions">
                  <button
                    type="button"
                    className="small-button"
                    disabled={confirmingMutation || asking}
                    onClick={onCancelMutation}
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    className="upload-button"
                    disabled={confirmingMutation || asking}
                    onClick={onConfirmMutation}
                  >
                    {confirmingMutation
                      ? "Applying..."
                      : `Confirm ${result.operation_type.replace("_", " ")}`}
                  </button>
                </div>
              )}
            </section>
          )}
          {confirmationDialogRequired && result && (
            <div className="confirmation-backdrop">
              <section
                className="confirmation-dialog"
                role="dialog"
                aria-modal="true"
                aria-labelledby="mutation-confirmation-title"
              >
                <h2 id="mutation-confirmation-title">
                  {result.operation_type === "drop_table"
                    ? "Confirm permanent table deletion"
                    : "Confirm large data change"}
                </h2>
                <p>
                  {result.operation_type === "drop_table" ? (
                    <>
                      This operation will delete the{" "}
                      <strong>{result.affected_table}</strong> table permanently.
                      Are you sure?
                    </>
                  ) : (
                    <>
                      This operation will affect{" "}
                      <strong>{result.row_count.toLocaleString()} rows</strong> in{" "}
                      <strong>{affectedDataset?.source_name ?? result.affected_table}</strong>.
                      Confirm only if this is intended.
                    </>
                  )}
                </p>
                <div className="confirmation-actions">
                  <button
                    type="button"
                    className="small-button"
                    disabled={confirmingMutation}
                    onClick={onCancelMutation}
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    className="small-button danger"
                    disabled={confirmingMutation}
                    onClick={onConfirmMutation}
                  >
                    {confirmingMutation
                      ? "Applying..."
                      : result.operation_type === "drop_table"
                        ? "Delete table permanently"
                        : "Confirm change"}
                  </button>
                </div>
              </section>
            </div>
          )}
          {result.status === "executed" && result.operation_type !== "select" && (
            <section className="result-section">
              <div className="notice success" role="status">
                {result.operation_type === "drop_table"
                  ? `Table ${result.affected_table} was permanently deleted.`
                  : `Change applied to ${
                      datasets.find(
                        (dataset) =>
                          dataset.table_name === result.affected_table,
                      )?.source_name ?? result.affected_table
                    }.`}
              </div>
              <h3>Applied change</h3>
              {result.rows.length > 0 && (
                <div className="table-scroll">
                  <table>
                    <thead>
                      <tr>{result.columns.map((column) => <th key={column}>{column}</th>)}</tr>
                    </thead>
                    <tbody>
                      {result.rows.map((row, index) => (
                        <tr key={index}>
                          {result.columns.map((column) => (
                            <td key={column}>{formatCell(row[column])}</td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          )}
          {result.status === "executed" && result.operation_type === "select" && (
            <section className="result-section">
              <h3>Results <span className="subtle">({result.row_count} rows)</span></h3>
              {result.rows.length === 0 ? (
                <div className="dataset-empty compact">The query returned no rows.</div>
              ) : (
                <div className="table-scroll">
                  <table>
                    <thead>
                      <tr>{result.columns.map((column) => <th key={column}>{column}</th>)}</tr>
                    </thead>
                    <tbody>
                      {result.rows.map((row, index) => (
                        <tr key={index}>
                          {result.columns.map((column) => (
                            <td key={column}>{formatCell(row[column])}</td>
                          ))}
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              {result.has_more && (
                <p className="result-note">Results are limited to the configured row limit.</p>
              )}
            </section>
          )}
          {result.status === "executed" &&
            result.operation_type === "select" &&
            result.relationships.length > 0 && (
              <section className="result-section">
                <h3>Make this joined result editable</h3>
                <p>
                  Create a separate dataset containing the complete joined result.
                  Edits will affect the new dataset only; the original tables stay unchanged.
                </p>
                {!materializationPreview ? (
                  <button
                    type="button"
                    className="upload-button"
                    disabled={materializing}
                    onClick={onPreviewMaterialization}
                  >
                    {materializing ? "Preparing preview..." : "Preview joined dataset"}
                  </button>
                ) : (
                  <div className="materialization-preview">
                    <h4>
                      {materializationPreview.dataset.source_name} ·{" "}
                      {materializationPreview.dataset.row_count.toLocaleString()} rows
                    </h4>
                    <p>
                      Confirm to save this independent editable dataset. The preview
                      shows up to {materializationPreview.rows.length} rows.
                    </p>
                    {materializationPreview.rows.length === 0 ? (
                      <div className="dataset-empty compact">
                        The joined result contains no rows.
                      </div>
                    ) : (
                      <div className="table-scroll">
                        <table>
                          <thead>
                            <tr>
                              {materializationPreview.dataset.columns.map((column) => (
                                <th key={column.name}>{column.name}</th>
                              ))}
                            </tr>
                          </thead>
                          <tbody>
                            {materializationPreview.rows.map((row, index) => (
                              <tr key={index}>
                                {materializationPreview.dataset.columns.map((column) => (
                                  <td key={column.name}>
                                    {formatCell(row[column.name])}
                                  </td>
                                ))}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    )}
                    <p className="confirmation-note">
                      This confirmation expires after five minutes.
                    </p>
                    <div className="confirmation-actions">
                      <button
                        type="button"
                        className="small-button"
                        disabled={materializing}
                        onClick={onCancelMaterialization}
                      >
                        Cancel
                      </button>
                      <button
                        type="button"
                        className="upload-button"
                        disabled={materializing}
                        onClick={onConfirmMaterialization}
                      >
                        {materializing
                          ? "Materializing..."
                          : `Create dataset with ${materializationPreview.dataset.row_count.toLocaleString()} rows`}
                      </button>
                    </div>
                  </div>
                )}
              </section>
            )}
        </div>
      )}
    </section>
  );
}
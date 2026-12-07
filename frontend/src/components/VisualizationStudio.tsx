import { useState } from "react";
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { QueryResponse, SavedVisualization } from "../services/api";

export default function VisualizationStudio({
  result,
  savedVisualizations,
  onOpenQuery,
  onSave,
  onDelete,
}: {
  result: QueryResponse | null;
  savedVisualizations: SavedVisualization[];
  onOpenQuery: () => void;
  onSave: (visualization: {
    name: string;
    query_id: string;
    chart_type: SavedVisualization["chart_type"];
    x_axis: string;
    y_axis: string;
  }) => Promise<void>;
  onDelete: (visualizationId: string) => Promise<void>;
}) {
  const [chartType, setChartType] =
    useState<SavedVisualization["chart_type"]>("bar");
  const [selectedXAxis, setSelectedXAxis] = useState("");
  const [selectedYAxis, setSelectedYAxis] = useState("");
  const [activeSavedId, setActiveSavedId] = useState("");
  const [visualizationName, setVisualizationName] = useState("");
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [saveError, setSaveError] = useState("");
  const activeSaved = savedVisualizations.find(
    (item) => item.visualization_id === activeSavedId,
  );
  const rows = activeSaved
    ? activeSaved.rows
    : result?.status === "executed" && result.operation_type === "select"
      ? result.rows
      : [];
  const columns = activeSaved?.columns ?? result?.columns ?? [];
  const question = activeSaved?.question ?? result?.question ?? "";
  const sql = activeSaved?.sql ?? result?.sql ?? "";
  const queryId = activeSaved?.query_id ?? result?.query_id ?? "";
  const numericColumns =
    rows.length > 0
      ? columns.filter((column) =>
          rows.some((row) => typeof row[column] === "number"),
        )
      : [];
  const categoryColumns =
    rows.length > 0
      ? columns.filter((column) => !numericColumns.includes(column))
      : [];
  const defaultXAxis =
    categoryColumns[0] ??
    columns.find((column) => column !== numericColumns[0]) ??
    "";
  const preferredXAxis =
    selectedXAxis || activeSaved?.x_axis || "";
  const xAxis =
    categoryColumns.includes(preferredXAxis) ||
    (!categoryColumns.length && columns.includes(preferredXAxis))
      ? preferredXAxis
      : defaultXAxis;
  const preferredYAxis =
    selectedYAxis || activeSaved?.y_axis || "";
  const yAxis = numericColumns.includes(preferredYAxis)
    ? preferredYAxis
    : numericColumns[0] ?? "";
  const categoryOptions = categoryColumns.length
    ? categoryColumns
    : columns.filter((column) => column !== yAxis);
  const chartColors = ["#8b5cf6", "#22c55e", "#38bdf8", "#f59e0b", "#f472b6"];

  async function saveCurrentVisualization() {
    if (!queryId || !xAxis || !yAxis) return;
    setSaving(true);
    setSaveError("");
    setFeedback("");
    try {
      await onSave({
        name: visualizationName.trim() || question || "Query visualization",
        query_id: queryId,
        chart_type: chartType,
        x_axis: xAxis,
        y_axis: yAxis,
      });
      setFeedback("Visualization saved to this workspace.");
    } catch (cause) {
      setSaveError(
        cause instanceof Error ? cause.message : "Could not save visualization.",
      );
    } finally {
      setSaving(false);
    }
  }

  async function removeVisualization(visualizationId: string) {
    setSaveError("");
    try {
      await onDelete(visualizationId);
      if (activeSavedId === visualizationId) setActiveSavedId("");
    } catch (cause) {
      setSaveError(
        cause instanceof Error ? cause.message : "Could not delete visualization.",
      );
    }
  }

  return (
    <section className="visualization-page">
      <div className="dataset-heading">
        <div>
          <h2>Visualizations</h2>
          <p>
            {activeSaved
              ? "Viewing a saved query result."
              : "Build a chart from the latest successful query result."}
          </p>
        </div>
      </div>
      {savedVisualizations.length > 0 && (
        <section className="saved-visualizations">
          <div className="preview-heading">
            <div>
              <h3>Saved visualizations</h3>
              <span>{savedVisualizations.length} in this workspace</span>
            </div>
          </div>
          <div className="saved-visualization-list">
            {savedVisualizations.map((item) => (
              <article className="saved-visualization" key={item.visualization_id}>
                <div>
                  <strong>{item.name}</strong>
                  <span>{item.chart_type} · {item.question}</span>
                </div>
                <div className="dataset-actions">
                  <button
                    className="small-button"
                    onClick={() => {
                      setActiveSavedId(item.visualization_id);
                      setChartType(item.chart_type);
                      setSelectedXAxis(item.x_axis);
                      setSelectedYAxis(item.y_axis);
                    }}
                  >
                    View
                  </button>
                  <button
                    className="small-button danger"
                    onClick={() => removeVisualization(item.visualization_id)}
                  >
                    Delete
                  </button>
                </div>
              </article>
            ))}
          </div>
        </section>
      )}
      {activeSaved && (
        <button
          className="small-button"
          onClick={() => {
            setActiveSavedId("");
            setSelectedXAxis("");
            setSelectedYAxis("");
            setChartType("bar");
          }}
        >
          Return to latest query
        </button>
      )}
      {saveError && <div className="notice failure" role="alert">{saveError}</div>}
      {feedback && <div className="notice success" role="status">{feedback}</div>}
      {rows.length === 0 ? (
        <div className="dataset-empty">
          <strong>No query results to chart</strong>
          <span>Run a SELECT query that returns rows, then come back here.</span>
          <button className="upload-button" onClick={onOpenQuery}>
            Open Query Workspace
          </button>
        </div>
      ) : numericColumns.length === 0 || !xAxis ? (
        <div className="notice">
          Charts need a numeric measure and a category column. Adjust your SELECT
          projection or add a GROUP BY aggregation.
        </div>
      ) : (
        <>
          <div className="chart-controls">
            <label>
              Chart type
              <select
                value={chartType}
                onChange={(event) =>
                  setChartType(
                    event.target.value as SavedVisualization["chart_type"],
                  )
                }
              >
                <option value="bar">Bar</option>
                <option value="line">Line</option>
                <option value="area">Area</option>
                <option value="pie">Pie</option>
              </select>
            </label>
            <label>
              Category
              <select
                value={xAxis}
                onChange={(event) => setSelectedXAxis(event.target.value)}
              >
                {categoryOptions.map((column) => (
                  <option key={column} value={column}>
                    {column}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Measure
              <select
                value={yAxis}
                onChange={(event) => setSelectedYAxis(event.target.value)}
              >
                {numericColumns.map((column) => (
                  <option key={column} value={column}>
                    {column}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <section className="chart-panel">
            <div className="preview-heading">
              <div>
                <h3>{result?.question || "Query result"}</h3>
                <span>
                  {chartType[0].toUpperCase() + chartType.slice(1)} chart ·{" "}
                  {rows.length} result rows
                </span>
              </div>
            </div>
            <div className="chart-canvas">
              <ResponsiveContainer width="100%" height="100%">
                {chartType === "bar" ? (
                  <BarChart data={rows}>
                    <CartesianGrid stroke="#27272a" strokeDasharray="3 3" />
                    <XAxis dataKey={xAxis} stroke="#a1a1aa" />
                    <YAxis stroke="#a1a1aa" />
                    <Tooltip />
                    <Legend />
                    <Bar dataKey={yAxis} fill={chartColors[0]} />
                  </BarChart>
                ) : chartType === "line" ? (
                  <LineChart data={rows}>
                    <CartesianGrid stroke="#27272a" strokeDasharray="3 3" />
                    <XAxis dataKey={xAxis} stroke="#a1a1aa" />
                    <YAxis stroke="#a1a1aa" />
                    <Tooltip />
                    <Legend />
                    <Line
                      type="monotone"
                      dataKey={yAxis}
                      stroke={chartColors[0]}
                      strokeWidth={2}
                    />
                  </LineChart>
                ) : chartType === "area" ? (
                  <AreaChart data={rows}>
                    <CartesianGrid stroke="#27272a" strokeDasharray="3 3" />
                    <XAxis dataKey={xAxis} stroke="#a1a1aa" />
                    <YAxis stroke="#a1a1aa" />
                    <Tooltip />
                    <Legend />
                    <Area
                      type="monotone"
                      dataKey={yAxis}
                      stroke={chartColors[0]}
                      fill={chartColors[0]}
                      fillOpacity={0.25}
                    />
                  </AreaChart>
                ) : (
                  <PieChart>
                    <Tooltip />
                    <Legend />
                    <Pie
                      data={rows}
                      dataKey={yAxis}
                      nameKey={xAxis}
                      outerRadius="75%"
                      label
                    >
                      {rows.map((row, index) => (
                        <Cell
                          key={String(row[xAxis]) + index}
                          fill={chartColors[index % chartColors.length]}
                        />
                      ))}
                    </Pie>
                  </PieChart>
                )}
              </ResponsiveContainer>
            </div>
          </section>
          {!activeSaved &&
            result?.status === "executed" &&
            result.operation_type === "select" && (
              <div className="save-visualization">
                <label>
                  Visualization name
                  <input
                    value={visualizationName}
                    onChange={(event) => setVisualizationName(event.target.value)}
                    placeholder={question || "Query visualization"}
                    maxLength={100}
                  />
                </label>
                {result.has_more && (
                  <p className="result-note">
                    Narrow the query before saving; the displayed result is truncated.
                  </p>
                )}
                <button
                  className="upload-button"
                  disabled={saving || !queryId || result.has_more}
                  onClick={saveCurrentVisualization}
                >
                  {saving ? "Saving..." : "Save visualization"}
                </button>
              </div>
            )}
          <p className="chart-source">
            Source query: <code>{sql}</code>
          </p>
        </>
      )}
    </section>
  );
}

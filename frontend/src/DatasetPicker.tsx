import { useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import type { Dataset } from "./services/api";

interface DatasetPickerProps {
  id?: string;
  datasets: Dataset[];
  value: string;
  disabled?: boolean;
  onChange: (tableName: string) => void;
}

function describe(dataset: Dataset): string {
  const stats = `${dataset.table_name} · ${dataset.row_count.toLocaleString()} rows · ${dataset.column_count} cols`;
  return dataset.file_format === "JOINED" ? `Joined copy · ${stats}` : stats;
}

export default function DatasetPicker({
  id = "active-dataset",
  datasets,
  value,
  disabled = false,
  onChange,
}: DatasetPickerProps) {
  const [open, setOpen] = useState(false);
  const [highlight, setHighlight] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  const listId = useId();

  const selectedIndex = datasets.findIndex((dataset) => dataset.table_name === value);
  const selected = selectedIndex >= 0 ? datasets[selectedIndex] : undefined;
  const isDisabled = disabled || datasets.length === 0;

  // Close when clicking anywhere outside the picker
  useEffect(() => {
    if (!open) return;
    function handlePointerDown(event: MouseEvent) {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", handlePointerDown);
    return () => document.removeEventListener("mousedown", handlePointerDown);
  }, [open]);

  // Keep the highlighted option visible while using the keyboard
  useEffect(() => {
    if (!open) return;
    listRef.current?.children[highlight]?.scrollIntoView({ block: "nearest" });
  }, [open, highlight]);

  // Close if the picker becomes disabled (e.g. while a query is running)
  useEffect(() => {
    if (isDisabled) setOpen(false);
  }, [isDisabled]);

  function openList() {
    setHighlight(Math.max(selectedIndex, 0));
    setOpen(true);
  }

  function choose(index: number) {
    const dataset = datasets[index];
    if (dataset) onChange(dataset.table_name);
    setOpen(false);
    triggerRef.current?.focus();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>) {
    switch (event.key) {
      case "ArrowDown":
        event.preventDefault();
        if (!open) openList();
        else setHighlight((current) => Math.min(current + 1, datasets.length - 1));
        break;
      case "ArrowUp":
        event.preventDefault();
        if (!open) openList();
        else setHighlight((current) => Math.max(current - 1, 0));
        break;
      case "Home":
        if (open) {
          event.preventDefault();
          setHighlight(0);
        }
        break;
      case "End":
        if (open) {
          event.preventDefault();
          setHighlight(datasets.length - 1);
        }
        break;
      case "Enter":
      case " ":
        event.preventDefault();
        if (!open) openList();
        else choose(highlight);
        break;
      case "Escape":
        if (open) {
          event.preventDefault();
          setOpen(false);
        }
        break;
      case "Tab":
        setOpen(false);
        break;
    }
  }

  const placeholder = datasets.length === 0 ? "Upload a dataset to begin" : "Select a dataset";

  return (
    <div className="dataset-picker" ref={rootRef} data-open={open || undefined}>
      <button
        ref={triggerRef}
        id={id}
        type="button"
        className="dataset-picker-trigger"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? listId : undefined}
        aria-activedescendant={open ? `${listId}-option-${highlight}` : undefined}
        disabled={isDisabled}
        onClick={() => (open ? setOpen(false) : openList())}
        onKeyDown={handleKeyDown}
        onKeyUp={(event) => {
          // Stops Firefox from also "clicking" the button when Space is released
          if (event.key === " ") event.preventDefault();
        }}
      >
        {selected ? (
          <>
            <span className="dataset-picker-badge" data-format={selected.file_format.toLowerCase()}>
              {selected.file_format}
            </span>
            <span className="dataset-picker-text">
              <span className="dataset-picker-name">{selected.source_name}</span>
              <span className="dataset-picker-meta">{describe(selected)}</span>
            </span>
          </>
        ) : (
          <span className="dataset-picker-placeholder">{placeholder}</span>
        )}
        <svg
          className="dataset-picker-chevron"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="m6 9 6 6 6-6" />
        </svg>
      </button>

      {open && (
        <ul
          className="dataset-picker-list"
          id={listId}
          ref={listRef}
          role="listbox"
          aria-label="Datasets"
          tabIndex={-1}
        >
          {datasets.map((dataset, index) => {
            const isSelected = dataset.table_name === value;
            return (
              <li
                key={dataset.table_name}
                id={`${listId}-option-${index}`}
                className="dataset-picker-option"
                role="option"
                aria-selected={isSelected}
                data-highlighted={index === highlight || undefined}
                onMouseEnter={() => setHighlight(index)}
                onClick={() => choose(index)}
              >
                <span className="dataset-picker-badge" data-format={dataset.file_format.toLowerCase()}>
                  {dataset.file_format}
                </span>
                <span className="dataset-picker-text">
                  <span className="dataset-picker-name">{dataset.source_name}</span>
                  <span className="dataset-picker-meta">{describe(dataset)}</span>
                </span>
                {isSelected && (
                  <svg
                    className="dataset-picker-check"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <path d="m5 12 5 5L20 7" />
                  </svg>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
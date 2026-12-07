import { useState } from "react";
import type { FuzzyMatchSuggestion } from "../services/api";

interface FuzzySuggestionPickerProps {
  suggestions: FuzzyMatchSuggestion[];
  submitting: boolean;
  onConfirm: (filterIndex: number, selectedValue: string) => void;
  onKeepOriginal: () => void;
}

export default function FuzzySuggestionPicker({
  suggestions,
  submitting,
  onConfirm,
  onKeepOriginal,
}: FuzzySuggestionPickerProps) {
  const [selected, setSelected] = useState<FuzzyMatchSuggestion | null>(null);

  return (
    <section className="fuzzy-suggestions" aria-labelledby="fuzzy-suggestions-title">
      <h3 id="fuzzy-suggestions-title">
        No exact matches found. Did you mean?
      </h3>
      <p>Choose a value to rerun the query with the same exact-match condition.</p>
      <fieldset disabled={submitting}>
        <legend className="visually-hidden">Suggested text values</legend>
        {suggestions.map((suggestion) => {
          const valueId = `fuzzy-${suggestion.filter_index}-${suggestion.suggested_value}`;
          const isSelected =
            selected?.filter_index === suggestion.filter_index &&
            selected.suggested_value === suggestion.suggested_value;
          return (
            <label
              className={`fuzzy-suggestion${isSelected ? " selected" : ""}`}
              htmlFor={valueId}
              key={valueId}
            >
              <input
                id={valueId}
                type="radio"
                name="fuzzy-suggestion"
                checked={isSelected}
                onChange={() => setSelected(suggestion)}
              />
              <span className="fuzzy-suggestion-value">
                {suggestion.suggested_value}
              </span>
              <span className="fuzzy-suggestion-meta">
                {suggestion.similarity}% similar to "{suggestion.original_value}"
                {" · "}column {suggestion.column_name}
              </span>
            </label>
          );
        })}
      </fieldset>
      <div className="confirmation-actions">
        <button
          type="button"
          className="small-button"
          disabled={submitting}
          onClick={onKeepOriginal}
        >
          Keep original query
        </button>
        <button
          type="button"
          className="upload-button"
          disabled={submitting || selected === null}
          onClick={() => {
            if (selected) {
              onConfirm(selected.filter_index, selected.suggested_value);
            }
          }}
        >
          {submitting ? "Running corrected query..." : "Confirm selection"}
        </button>
      </div>
    </section>
  );
}

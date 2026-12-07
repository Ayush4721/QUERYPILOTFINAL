import type { FormEventHandler, KeyboardEvent } from "react";

interface ClarificationInputProps {
  value: string;
  submitting: boolean;
  onChange: (value: string) => void;
  onSubmit: FormEventHandler<HTMLFormElement>;
}

export default function ClarificationInput({
  value,
  submitting,
  onChange,
  onSubmit,
}: ClarificationInputProps) {
  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || event.shiftKey) return;
    event.preventDefault();
    if (!submitting && value.trim()) {
      event.currentTarget.form?.requestSubmit();
    }
  }

  return (
    <form className="clarification-form" onSubmit={onSubmit}>
      <label htmlFor="clarification-response">Your clarification</label>
      <textarea
        id="clarification-response"
        value={value}
        disabled={submitting}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={handleKeyDown}
        aria-describedby="clarification-keyboard-help"
        placeholder="Type your answer. Shift+Enter adds a new line."
        rows={3}
      />
      <div className="query-form-footer">
        <span id="clarification-keyboard-help">
          Enter submits; Shift+Enter inserts a new line.
        </span>
        <button
          type="submit"
          className="upload-button"
          disabled={submitting || !value.trim()}
        >
          {submitting ? "Sending..." : "Send clarification"}
        </button>
      </div>
    </form>
  );
}

import { useId, useMemo, useState } from "react";

import { newSubmissionId, submitReview, type ReviewOutcome } from "../api/review";
import type { GateResult, ProposalView } from "../api/types";
import {
  CATEGORIES,
  fromProposal,
  isDirty,
  MAX_LINE_ITEMS,
  MAX_NOTES,
  MAX_SCOPE_ITEMS,
  newLineItem,
  newScopeItem,
  toEdit,
  validateDraft,
  type EditableLineItem,
  type EditableProposal,
  type EditableScopeItem,
  type NoteList,
} from "../lib/edits";
import { formatAmount, formatHundredths, lineAmount, previewTotals, toHundredths } from "../lib/money";
import { GateList } from "./GateList";

type Conflict =
  | { kind: "blocking"; results: GateResult[] }
  | { kind: "advisory"; results: GateResult[] };

interface ReviewPanelProps {
  runId: string;
  proposal: ProposalView;
  gateResults: GateResult[];
  /** Reload the run; `notice` is shown above the reloaded state. */
  onReload: (notice?: string) => void | Promise<void>;
  /** Injection seam for tests (transport retry delays). */
  retryDelaysMs?: number[];
}

const NOTE_LABELS: Record<NoteList, string> = {
  assumptions: "Assumptions",
  risks: "Risks",
  exclusions: "Exclusions",
};

export function ReviewPanel({ runId, proposal, gateResults, onReload, retryDelaysMs }: ReviewPanelProps) {
  const [draft, setDraft] = useState<EditableProposal>(() => fromProposal(proposal.proposal));
  const [override, setOverride] = useState(false);
  const [busy, setBusy] = useState(false);
  const [showErrors, setShowErrors] = useState(false);
  const [conflict, setConflict] = useState<Conflict | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const summaryId = useId();

  const errors = useMemo(() => validateDraft(draft), [draft]);
  const dirty = isDirty(draft, proposal.proposal);
  const preview = previewTotals(draft.lineItems);
  const fieldError = (key: string) => (showErrors ? errors[key] : undefined);

  const update = (change: (current: EditableProposal) => EditableProposal) => {
    setDraft(change);
    setConflict(null);
  };
  const updateScope = (key: string, patch: Partial<EditableScopeItem>) =>
    update((d) => ({
      ...d,
      scopeItems: d.scopeItems.map((item) => (item.key === key ? { ...item, ...patch } : item)),
    }));
  const updateLine = (key: string, patch: Partial<EditableLineItem>) =>
    update((d) => ({
      ...d,
      lineItems: d.lineItems.map((item) => (item.key === key ? { ...item, ...patch } : item)),
    }));

  const decide = async (decision: "approve" | "reject") => {
    if (busy) {
      return;
    }
    if (decision === "approve" && dirty && Object.keys(errors).length > 0) {
      setShowErrors(true);
      setMessage("Fix the highlighted fields before approving.");
      return;
    }
    setBusy(true);
    setMessage(null);
    setConflict(null);
    // One submission id per click; the retry loop inside reuses it (CC2).
    const outcome: ReviewOutcome = await submitReview(
      {
        runId,
        expectedVersion: proposal.version,
        decision,
        edits: decision === "approve" && dirty ? toEdit(draft) : null,
        advisoryOverride: override,
      },
      { submissionId: newSubmissionId(), retryDelaysMs },
    );
    if (outcome.kind === "accepted") {
      // Stay busy until the reload shows the claimed run: a second click before that would
      // be a new decision on a version that is already decided.
      await onReload();
      setBusy(false);
      return;
    }
    setBusy(false);
    switch (outcome.kind) {
      case "blocking":
        setConflict({ kind: "blocking", results: outcome.gateResults });
        setMessage("Blocking gates failed for this version. Fix the proposal, then approve again.");
        return;
      case "advisory":
        setConflict({ kind: "advisory", results: outcome.advisoryResults });
        setMessage(
          "Advisory flags need your confirmation: tick the override box to approve over them, or change the proposal.",
        );
        return;
      case "stale":
        await onReload(
          "This proposal changed or was already decided elsewhere. The current state of the run is shown.",
        );
        return;
      case "invalid":
        setShowErrors(true);
        setMessage(
          outcome.error === "edits_do_not_form_a_valid_proposal"
            ? "The edited proposal is not valid. Check ids, numbers and required text."
            : `The API rejected the request (${outcome.error}).`,
        );
        return;
      case "conflict":
        setMessage(`The decision was refused (${outcome.error}). Reload the page and try again.`);
        return;
      case "failed":
        setMessage(outcome.message);
        return;
    }
  };

  const scopeOptions = draft.scopeItems.map((item) => item.id);

  return (
    <section aria-labelledby="review-heading" className="panel review wide" data-testid="review-panel">
      <div className="review-head">
        <h2 id="review-heading">Review proposal</h2>
        <span className="muted">Version {proposal.version}</span>
      </div>

      <GateList results={gateResults} title="Gate results (current version)" testId="gates-current" />
      {conflict && (
        <GateList
          results={conflict.results}
          title={conflict.kind === "blocking" ? "Gate results for your decision" : "Advisory flags for your decision"}
          testId="gates-conflict"
        />
      )}

      <label className="block-label" htmlFor={summaryId}>
        Summary
      </label>
      <textarea
        id={summaryId}
        rows={3}
        value={draft.summary}
        onChange={(e) => update((d) => ({ ...d, summary: e.target.value }))}
        aria-invalid={Boolean(fieldError("summary"))}
      />
      <FieldError message={fieldError("summary")} />

      <h3>Scope items</h3>
      {draft.scopeItems.length === 0 && (
        <p className="muted">No scope items. Add at least one, and map a line item to it.</p>
      )}
      <ul className="scope-list">
        {draft.scopeItems.map((item) => (
          <li key={item.key} className="scope-item" data-testid="scope-item" data-id={item.id}>
            <div className="scope-row">
              <code>{item.id}</code>
              <input
                aria-label={`Title of scope item ${item.id}`}
                value={item.title}
                placeholder="Title"
                onChange={(e) => updateScope(item.key, { title: e.target.value })}
                aria-invalid={Boolean(fieldError(`${item.key}:title`))}
              />
              <button
                type="button"
                className="link-button"
                onClick={() =>
                  update((d) => ({ ...d, scopeItems: d.scopeItems.filter((s) => s.key !== item.key) }))
                }
              >
                Remove scope item {item.id}
              </button>
            </div>
            <FieldError message={fieldError(`${item.key}:title`)} />
            <textarea
              aria-label={`Description of scope item ${item.id}`}
              rows={2}
              value={item.description}
              placeholder="Description"
              onChange={(e) => updateScope(item.key, { description: e.target.value })}
              aria-invalid={Boolean(fieldError(`${item.key}:description`))}
            />
            <FieldError message={fieldError(`${item.key}:description`)} />
          </li>
        ))}
      </ul>
      <button
        type="button"
        disabled={draft.scopeItems.length >= MAX_SCOPE_ITEMS}
        onClick={() => update((d) => ({ ...d, scopeItems: [...d.scopeItems, newScopeItem(d)] }))}
      >
        Add scope item
      </button>

      <h3>Line items</h3>
      <div className="table-scroll">
        <table className="data-table line-items" data-testid="line-items">
          <caption className="visually-hidden">Line items, editable</caption>
          <thead>
            <tr>
              <th scope="col">Id</th>
              <th scope="col">Scope item</th>
              <th scope="col">Category</th>
              <th scope="col">Description</th>
              <th scope="col" className="num">
                Hours
              </th>
              <th scope="col" className="num">
                Rate (USD/h)
              </th>
              <th scope="col" className="num">
                Amount (USD)
              </th>
              <th scope="col">
                <span className="visually-hidden">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {draft.lineItems.map((item) => {
              const hours = toHundredths(item.hours);
              const rate = toHundredths(item.rate);
              const amount = hours !== null && rate !== null ? formatHundredths(lineAmount(hours, rate)) : "-";
              const mapped = scopeOptions.includes(item.scopeItemId);
              return (
                <tr key={item.key} data-testid="line-item" data-id={item.id}>
                  <td>
                    <code>{item.id}</code>
                  </td>
                  <td>
                    <select
                      aria-label={`Scope item of line ${item.id}`}
                      value={item.scopeItemId}
                      onChange={(e) => updateLine(item.key, { scopeItemId: e.target.value })}
                    >
                      {!mapped && <option value={item.scopeItemId}>{item.scopeItemId || "(none)"} (missing)</option>}
                      {scopeOptions.map((id) => (
                        <option key={id} value={id}>
                          {id}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td>
                    <select
                      aria-label={`Category of line ${item.id}`}
                      value={item.category}
                      onChange={(e) =>
                        updateLine(item.key, { category: e.target.value as EditableLineItem["category"] })
                      }
                    >
                      {CATEGORIES.map((category) => (
                        <option key={category} value={category}>
                          {category}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td>
                    <textarea
                      aria-label={`Description of line ${item.id}`}
                      rows={2}
                      value={item.description}
                      onChange={(e) => updateLine(item.key, { description: e.target.value })}
                      aria-invalid={Boolean(fieldError(`${item.key}:description`))}
                    />
                    <FieldError message={fieldError(`${item.key}:description`)} />
                  </td>
                  <td className="num">
                    <input
                      aria-label={`Hours for line ${item.id}`}
                      inputMode="decimal"
                      className="num-input"
                      value={item.hours}
                      onChange={(e) => updateLine(item.key, { hours: e.target.value })}
                      aria-invalid={Boolean(fieldError(`${item.key}:hours`))}
                    />
                    <FieldError message={fieldError(`${item.key}:hours`)} />
                  </td>
                  <td className="num">
                    <input
                      aria-label={`Rate for line ${item.id}`}
                      inputMode="decimal"
                      className="num-input"
                      value={item.rate}
                      onChange={(e) => updateLine(item.key, { rate: e.target.value })}
                      aria-invalid={Boolean(fieldError(`${item.key}:rate`))}
                    />
                    <FieldError message={fieldError(`${item.key}:rate`)} />
                  </td>
                  <td className="num">{amount}</td>
                  <td>
                    <button
                      type="button"
                      className="link-button"
                      onClick={() =>
                        update((d) => ({ ...d, lineItems: d.lineItems.filter((l) => l.key !== item.key) }))
                      }
                    >
                      Remove line {item.id}
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <button
        type="button"
        disabled={draft.lineItems.length >= MAX_LINE_ITEMS}
        onClick={() => update((d) => ({ ...d, lineItems: [...d.lineItems, newLineItem(d)] }))}
      >
        Add line item
      </button>

      <dl className="totals" data-testid="totals">
        <div>
          <dt>Total hours</dt>
          <dd>{dirty ? (preview?.hours ?? "-") : formatAmount(proposal.total_hours)}</dd>
        </div>
        <div>
          <dt>Total USD</dt>
          <dd>{dirty ? (preview?.usd ?? "-") : formatAmount(proposal.total_usd)}</dd>
        </div>
      </dl>
      <p className="muted small">
        {dirty
          ? "Preview of your edits. The server recomputes the totals when you approve."
          : "Totals of the current version, computed by the server."}
      </p>

      <div className="notes-grid">
        {(Object.keys(NOTE_LABELS) as NoteList[]).map((list) => (
          <NoteEditor
            key={list}
            list={list}
            items={draft[list]}
            errorFor={(index) => fieldError(`${list}:${index}`)}
            onChange={(items) => update((d) => ({ ...d, [list]: items }))}
          />
        ))}
      </div>

      <div className="decision">
        <label className="checkbox">
          <input
            type="checkbox"
            checked={override}
            onChange={(e) => setOverride(e.target.checked)}
          />
          Approve over advisory flags (the override is stored with the approved version)
        </label>
        {message && (
          <p role="alert" className="notice notice-warning" data-testid="review-message">
            {message}
          </p>
        )}
        <div className="actions">
          <button type="button" className="primary" disabled={busy} onClick={() => void decide("approve")}>
            {busy ? "Submitting..." : dirty ? "Approve with edits" : "Approve"}
          </button>
          <button type="button" className="danger" disabled={busy} onClick={() => void decide("reject")}>
            Reject
          </button>
        </div>
      </div>
    </section>
  );
}

function FieldError({ message }: { message?: string }) {
  return message ? <span className="field-error">{message}</span> : null;
}

interface NoteEditorProps {
  list: NoteList;
  items: string[];
  errorFor: (index: number) => string | undefined;
  onChange: (items: string[]) => void;
}

function NoteEditor({ list, items, errorFor, onChange }: NoteEditorProps) {
  const label = NOTE_LABELS[list];
  const singular = label.toLowerCase().replace(/s$/, "");
  return (
    <fieldset className="notes">
      <legend>{label}</legend>
      {items.length === 0 && <p className="muted small">None.</p>}
      {items.map((note, index) => (
        <div key={index} className="note-row">
          <textarea
            aria-label={`${label} ${index + 1}`}
            rows={2}
            value={note}
            onChange={(e) => onChange(items.map((n, i) => (i === index ? e.target.value : n)))}
            aria-invalid={Boolean(errorFor(index))}
          />
          <button
            type="button"
            className="link-button"
            onClick={() => onChange(items.filter((_, i) => i !== index))}
          >
            Remove {singular} {index + 1}
          </button>
          <FieldError message={errorFor(index)} />
        </div>
      ))}
      <button type="button" disabled={items.length >= MAX_NOTES} onClick={() => onChange([...items, ""])}>
        Add {singular}
      </button>
    </fieldset>
  );
}

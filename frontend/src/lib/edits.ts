// The reviewer's working copy of a proposal and its conversion to a `ProposalEdit` (CC3).
// Built field by field: `Proposal.stated_totals` never reaches the request, and the edit
// model has no totals at all (the server recomputes them).
import type { Category, Proposal, ProposalEdit } from "../api/types";
import { amountError, MAX_LINE_HOURS, MAX_RATE_USD } from "./money";

export type EditableScopeItem = { key: string; id: string; title: string; description: string };
export type EditableLineItem = {
  key: string;
  id: string;
  scopeItemId: string;
  category: Category;
  description: string;
  hours: string;
  rate: string;
};
export type NoteList = "assumptions" | "risks" | "exclusions";
export type EditableProposal = {
  summary: string;
  scopeItems: EditableScopeItem[];
  lineItems: EditableLineItem[];
  assumptions: string[];
  risks: string[];
  exclusions: string[];
};

export const CATEGORIES: Category[] = [
  "setup",
  "migration",
  "theme",
  "integration",
  "seo",
  "qa",
  "pm",
];
export const MAX_SCOPE_ITEMS = 50;
export const MAX_LINE_ITEMS = 200;
export const MAX_NOTES = 30;
const ID_PATTERN = /^[A-Za-z0-9_-]{1,32}$/;

export function fromProposal(proposal: Proposal): EditableProposal {
  return {
    summary: proposal.summary,
    scopeItems: proposal.scope_items.map((item) => ({
      key: `scope:${item.id}`,
      id: item.id,
      title: item.title,
      description: item.description,
    })),
    lineItems: proposal.line_items.map((item) => ({
      key: `line:${item.id}`,
      id: item.id,
      scopeItemId: item.scope_item_id,
      category: item.category,
      description: item.description,
      hours: item.hours,
      rate: item.rate,
    })),
    assumptions: [...(proposal.assumptions ?? [])],
    risks: [...(proposal.risks ?? [])],
    exclusions: [...(proposal.exclusions ?? [])],
  };
}

export function toEdit(draft: EditableProposal): ProposalEdit {
  return {
    summary: draft.summary.trim(),
    scope_items: draft.scopeItems.map((item) => ({
      id: item.id,
      title: item.title.trim(),
      description: item.description.trim(),
    })),
    line_items: draft.lineItems.map((item) => ({
      id: item.id,
      scope_item_id: item.scopeItemId,
      category: item.category,
      description: item.description.trim(),
      // Strings, exactly as typed: the server parses and rounds them (no float drift).
      hours: item.hours.trim(),
      rate: item.rate.trim(),
    })),
    assumptions: draft.assumptions.map((note) => note.trim()),
    risks: draft.risks.map((note) => note.trim()),
    exclusions: draft.exclusions.map((note) => note.trim()),
  };
}

/** True when the working copy differs from the proposal it was loaded from. */
export function isDirty(draft: EditableProposal, original: Proposal): boolean {
  return JSON.stringify(toEdit(draft)) !== JSON.stringify(toEdit(fromProposal(original)));
}

/** The first unused id `<prefix>-<n>` among `existing`. */
export function nextId(prefix: string, existing: string[]): string {
  const taken = new Set(existing);
  for (let n = 1; ; n += 1) {
    const id = `${prefix}-${n}`;
    if (!taken.has(id)) {
      return id;
    }
  }
}

export function newScopeItem(draft: EditableProposal): EditableScopeItem {
  const id = nextId("S-new", draft.scopeItems.map((item) => item.id));
  return { key: `scope:${id}`, id, title: "", description: "" };
}

export function newLineItem(draft: EditableProposal): EditableLineItem {
  const id = nextId("L-new", draft.lineItems.map((item) => item.id));
  return {
    key: `line:${id}`,
    id,
    scopeItemId: draft.scopeItems[0]?.id ?? "",
    category: "setup",
    description: "",
    hours: "",
    rate: draft.lineItems[0]?.rate ?? "",
  };
}

function textError(value: string, max: number): string | null {
  const length = value.trim().length;
  if (length === 0) {
    return "Required";
  }
  return length > max ? `At most ${max} characters` : null;
}

/** Field errors keyed by `<item key>:<field>` (or `summary`, `<list>:<index>`). */
export function validateDraft(draft: EditableProposal): Record<string, string> {
  const errors: Record<string, string> = {};
  const put = (key: string, message: string | null) => {
    if (message) {
      errors[key] = message;
    }
  };
  put("summary", textError(draft.summary, 2000));
  for (const item of draft.scopeItems) {
    put(`${item.key}:id`, ID_PATTERN.test(item.id) ? null : "Invalid id");
    put(`${item.key}:title`, textError(item.title, 200));
    put(`${item.key}:description`, textError(item.description, 2000));
  }
  for (const item of draft.lineItems) {
    put(`${item.key}:id`, ID_PATTERN.test(item.id) ? null : "Invalid id");
    put(`${item.key}:description`, textError(item.description, 2000));
    put(`${item.key}:hours`, amountError(item.hours, MAX_LINE_HOURS));
    put(`${item.key}:rate`, amountError(item.rate, MAX_RATE_USD));
  }
  for (const list of ["assumptions", "risks", "exclusions"] as const) {
    draft[list].forEach((note, index) => put(`${list}:${index}`, textError(note, 2000)));
  }
  return errors;
}

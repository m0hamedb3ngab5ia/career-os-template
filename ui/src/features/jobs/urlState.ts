import { useCallback } from "react";
import { useSearchParams } from "react-router";
import type { StageKey, TabKey, ViewKey } from "./types";

// Jobs view state lives in the query string (docs/_archive/UI.md "URL state"):
//   ?tab=recommended|inprogress|notscored|applied  &stage=applied|screening|interview|offer|closed (Applied tab)  &view=list|table|board  &q=<search>  &loc=<location contains>  &posted=7|14|30 (posted within N days; absent = any)  &sort=[-]fit|company|…
//   &cols=<hidden column keys>  &sel=<selected job ids>
//   &f.<field>=v1,v2 (column value filter; literal commas in a value are backslash-escaped so they survive the
//   split; URLSearchParams itself percent-encodes the rest, so values aren't double-encoded)  &f.<field>=min..max (number
//   or ISO date range, either side may be empty). Fields: see FILTERS.
// Defaults are left out so /jobs stays clean.

export const TABS: TabKey[] = ["recommended", "inprogress", "applied", "notscored"];
export const DEFAULT_TAB: TabKey = "recommended";
export const VIEWS: ViewKey[] = ["list", "table", "board"];
/** "Posted within" choices, in days (0 = any). */
export const POSTED_WITHIN = [7, 14, 30] as const;
export const DEFAULT_VIEW: ViewKey = "list";
/** Applied-tab sub-tabs (REQ-128, Q-028): statuses 1:1; Closed = rejected + withdrawn; ghosted shows only under All. */
export const STAGES: { key: StageKey; label: string; statuses: string[] }[] = [
  { key: "applied", label: "Applied", statuses: ["applied"] },
  { key: "screening", label: "Screening", statuses: ["screening"] },
  { key: "interview", label: "Interview", statuses: ["interview"] },
  { key: "offer", label: "Offer", statuses: ["offer"] },
  { key: "closed", label: "Closed", statuses: ["rejected", "withdrawn"] },
];
/** The view to show: the URL's, else the remembered one (ui.jobs_view), else List. Board only exists on Applied. */
export function effectiveView(view: ViewKey | "", remembered: ViewKey | undefined, tab: TabKey): ViewKey {
  const v = view || remembered || DEFAULT_VIEW;
  return v === "board" && tab !== "applied" ? DEFAULT_VIEW : v;
}
export const SORT_KEYS = ["fit", "prescore", "company", "location", "status", "tier", "found_at", "applied_at", "updated_at"] as const;
export type SortKey = (typeof SORT_KEYS)[number];
export const DEFAULT_SORT = "-fit";
/** Columns the chooser can hide (the checkbox and Company always show). */
export const HIDEABLE = [
  "role",
  "location",
  "tier",
  "fit",
  "status",
  "category",
  "safety",
  "qa",
  "qa_passed",
  "ats",
  "posted",
  "found",
  "applied",
  "closes_at",
  "next",
] as const;

/** Column filters (docs/_archive/UI.md "Jobs"): value lists, and min..max ranges on numbers and ISO dates. `param` is
 *  the API query key when it differs from the field (exact locations vs the `location` substring search). */
export const FILTERS = {
  company: { kind: "values" },
  location: { kind: "values", param: "location_in" },
  status: { kind: "values" },
  tier: { kind: "values" },
  category: { kind: "values" },
  safety: { kind: "values" },
  ats: { kind: "values" },
  qa_passed: { kind: "values" },
  fit: { kind: "range" },
  qa_score: { kind: "range" },
  found_at: { kind: "date" },
  applied_at: { kind: "date" },
  closes_at: { kind: "date" },
} as const satisfies Record<string, { kind: "values" | "range" | "date"; param?: string }>;
export type FilterField = keyof typeof FILTERS;
export type ColumnFilter = { kind: "values"; values: string[] } | { kind: "range"; min: string; max: string };
export type Filters = Partial<Record<FilterField, ColumnFilter>>;

export interface JobsView {
  tab: TabKey;
  /** Applied tab only; "" = all stages. */
  stage: StageKey | "";
  /** From the URL only; "" = not chosen yet (see effectiveView). */
  view: ViewKey | "";
  q: string;
  location: string;
  /** Posted within N days; 0 = any. */
  posted: number;
  sort: string;
  hidden: string[];
  selected: string[];
  filters: Filters;
}

export function isFilterField(f: string): f is FilterField {
  return Object.hasOwn(FILTERS, f);
}

/** Splits on unescaped commas and unescapes "\," and "\\", scanning left to right so a literal trailing
 *  backslash in one value can never make the following comma look escaped. */
function splitEscaped(raw: string): string[] {
  const out: string[] = [];
  let cur = "";
  for (let i = 0; i < raw.length; i++) {
    const c = raw[i];
    if (c === "\\" && i + 1 < raw.length) {
      cur += raw[++i];
    } else if (c === ",") {
      out.push(cur);
      cur = "";
    } else {
      cur += c;
    }
  }
  out.push(cur);
  return out;
}

function readFilter(field: FilterField, raw: string): ColumnFilter | null {
  if (FILTERS[field].kind === "values") {
    const values = splitEscaped(raw).filter(Boolean);
    return values.length ? { kind: "values", values } : null;
  }
  const at = raw.indexOf("..");
  if (at < 0) return null;
  const [min, max] = [raw.slice(0, at).trim(), raw.slice(at + 2).trim()];
  return min || max ? { kind: "range", min, max } : null;
}

function writeFilter(f: ColumnFilter): string {
  return f.kind === "values" ? f.values.map((v) => v.replace(/\\/g, "\\\\").replace(/,/g, "\\,")).join(",") : `${f.min}..${f.max}`;
}

function list(v: string | null): string[] {
  return v ? v.split(",").filter(Boolean) : [];
}

function validSort(s: string | null): string {
  if (!s) return DEFAULT_SORT;
  return (SORT_KEYS as readonly string[]).includes(s.replace(/^-/, "")) ? s : DEFAULT_SORT;
}

export function readView(p: URLSearchParams): JobsView {
  const tab = p.get("tab");
  return {
    tab: (TABS as string[]).includes(tab ?? "") ? (tab as TabKey) : DEFAULT_TAB,
    stage: tab === "applied" && STAGES.some((x) => x.key === p.get("stage")) ? (p.get("stage") as StageKey) : "",
    view: (VIEWS as string[]).includes(p.get("view") ?? "") ? (p.get("view") as ViewKey) : "",
    q: p.get("q") ?? "",
    location: p.get("loc") ?? "",
    posted: (POSTED_WITHIN as readonly number[]).includes(Number(p.get("posted"))) ? Number(p.get("posted")) : 0,
    sort: validSort(p.get("sort")),
    hidden: list(p.get("cols")).filter((c) => (HIDEABLE as readonly string[]).includes(c)),
    selected: list(p.get("sel")),
    filters: readFilters(p),
  };
}

function readFilters(p: URLSearchParams): Filters {
  const out: Filters = {};
  for (const [k, v] of p) {
    if (!k.startsWith("f.")) continue;
    const field = k.slice(2);
    if (!isFilterField(field)) continue;
    const f = readFilter(field, v);
    if (f) out[field] = f;
  }
  return out;
}

export function writeView(p: URLSearchParams, patch: Partial<JobsView>): URLSearchParams {
  const next = new URLSearchParams(p);
  const set = (k: string, v: string, dflt = "") => (v && v !== dflt ? next.set(k, v) : next.delete(k));
  if (patch.tab !== undefined) set("tab", patch.tab, DEFAULT_TAB);
  if (patch.view !== undefined) set("view", patch.view);
  if (patch.stage !== undefined) set("stage", patch.stage);
  if (patch.tab !== undefined && patch.tab !== "applied" && patch.stage === undefined) next.delete("stage");
  if (patch.q !== undefined) set("q", patch.q.trim());
  if (patch.location !== undefined) set("loc", patch.location.trim());
  if (patch.posted !== undefined) set("posted", patch.posted ? String(patch.posted) : "")
  if (patch.sort !== undefined) set("sort", patch.sort, DEFAULT_SORT);
  if (patch.hidden !== undefined) set("cols", patch.hidden.join(","));
  if (patch.selected !== undefined) set("sel", patch.selected.join(","));
  if (patch.filters !== undefined) {
    for (const k of [...next.keys()]) if (k.startsWith("f.")) next.delete(k);
    for (const [field, f] of Object.entries(patch.filters)) if (f) next.set(`f.${field}`, writeFilter(f));
  }
  return next;
}

/** Numbers and dates read best biggest/newest first; names and codes A to Z. */
const DESC_FIRST = new Set(["fit", "found_at", "applied_at", "updated_at"]);

export function toggleSort(current: string, key: SortKey): string {
  const col = current.replace(/^-/, "");
  if (col === key) return current.startsWith("-") ? key : `-${key}`;
  return DESC_FIRST.has(key) ? `-${key}` : key;
}

const SORT_NAMES: Record<string, string> = {
  fit: "fit",
  company: "company",
  location: "location",
  status: "status",
  tier: "tier",
  found_at: "found date",
  applied_at: "applied date",
  updated_at: "last update",
};

/** "highest first", "A to Z", "newest first". */
export function sortDirection(sort: string): string {
  const desc = sort.startsWith("-");
  const col = sort.replace(/^-/, "");
  return col === "fit"
      ? desc ? "highest first" : "lowest first"
      : DESC_FIRST.has(col)
        ? desc ? "newest first" : "oldest first"
        : col === "tier"
          ? desc ? "C to A" : "A to C"
          : desc ? "Z to A" : "A to Z";
}

export function sortCaption(sort: string): string {
  const col = sort.replace(/^-/, "");
  return `sorted by ${SORT_NAMES[col] ?? col}, ${sortDirection(sort)}`;
}

export function useJobsView() {
  const [params, setParams] = useSearchParams();
  const view = readView(params);
  // Selection and typing replace the history entry; tab, sort and columns are real navigation steps.
  const update = useCallback(
    (patch: Partial<JobsView>, replace = false) => setParams((p) => writeView(p, patch), { replace }),
    [setParams],
  );
  return [view, update] as const;
}

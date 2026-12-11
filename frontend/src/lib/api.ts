/**
 * The browser's calls to the web UI's own server.
 *
 * The browser only ever talks to the server it loaded the page from. That
 * server (src/app/api/) forwards each call to the Python API. Every response
 * is checked here before the UI uses it.
 */

import { parseAgentEvent, type AgentEvent } from "@/lib/events";
import { isObject, isRows, isStringArray } from "@/lib/json";
import { readSse, StreamError } from "@/lib/sse";

export interface Column {
  name: string;
  type: string;
}

export interface DatasetInfo {
  name: string;
  rowCount: number;
  columns: Column[];
  sample: unknown[][];
  /** Where the data comes from, for a snapshot of a Postgres table; "" for an uploaded file. */
  note: string;
}

export interface AgentStatus {
  ready: boolean;
  detail: string;
}

/** How the connection to Postgres is protected (backend/app/postgres.py, tls_status). */
export type Tls = "verified" | "unverified" | "off";

/** A table that an import copied into a snapshot. */
export interface ImportedTable {
  /** The snapshot's dataset name, such as pg_orders. */
  name: string;
  /** The Postgres table, as SQL writes it, such as public.orders. */
  source: string;
  rowCount: number;
  note: string;
}

/** What one import did. */
export interface ImportResult {
  /** When the snapshots were taken, ISO 8601 in UTC. */
  takenAt: string;
  tables: ImportedTable[];
  /** Snapshots of an earlier import that this one removed. */
  removed: string[];
}

/** Can tables be imported from Postgres, what from, and the last import. */
export interface PostgresStatus {
  configured: boolean;
  /** Why tables can't be imported, when they can't. */
  detail: string;
  tls: Tls | null;
  /** POSTGRES_TABLES, or [] to import the tables of trusted owners in `schemas`. */
  tables: string[];
  schemas: string[];
  lastImport: ImportResult | null;
}

/** The start of every snapshot's dataset name (SNAPSHOT_PREFIX in backend/app/datastore.py). */
export const SNAPSHOT_PREFIX = "pg_";

/** The largest data file the server accepts (MAX_UPLOAD_BYTES in backend/app/datastore.py). */
export const MAX_UPLOAD_BYTES = 50 * 1024 * 1024;

/** A request that failed, with a message for the user. */
export class ApiError extends Error {
  override name = "ApiError";
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

/** The message in a FastAPI error body: {"detail": "..."} or a list of problems. */
function detailOf(body: unknown): string | null {
  if (!isObject(body)) {
    return null;
  }
  const { detail } = body;
  if (typeof detail === "string") {
    return detail;
  }
  if (!Array.isArray(detail)) {
    return null;
  }
  const messages = detail
    .map((problem) => (isObject(problem) && typeof problem.msg === "string" ? problem.msg : ""))
    .filter((message) => message !== "");
  return messages.length > 0 ? messages.join(" ") : null;
}

async function failure(response: Response): Promise<ApiError> {
  const body: unknown = await response.json().catch(() => null); // the body may not be JSON
  const fallback = `The server answered with an error (${String(response.status)}).`;
  return new ApiError(detailOf(body) ?? fallback, response.status);
}

function unexpected(what: string): ApiError {
  return new ApiError(`The server sent ${what} in an unexpected format.`, 502);
}

async function fetchJson(path: string, init?: RequestInit): Promise<unknown> {
  const response = await fetch(path, init);
  if (!response.ok) {
    throw await failure(response);
  }
  return response.json();
}

function parseColumns(value: unknown): Column[] | null {
  if (!Array.isArray(value)) {
    return null;
  }
  const columns: Column[] = [];
  for (const item of value) {
    if (!isObject(item) || typeof item.name !== "string" || typeof item.type !== "string") {
      return null;
    }
    columns.push({ name: item.name, type: item.type });
  }
  return columns;
}

export function parseDatasetInfo(value: unknown): DatasetInfo {
  if (isObject(value)) {
    const { name, row_count: rowCount, sample, note = "" } = value;
    const columns = parseColumns(value.columns);
    if (
      typeof name === "string" &&
      typeof rowCount === "number" &&
      columns &&
      isRows(sample) &&
      typeof note === "string"
    ) {
      return { name, rowCount, columns, sample, note };
    }
  }
  throw unexpected("dataset details");
}

function parseImportedTable(value: unknown): ImportedTable | null {
  if (!isObject(value)) {
    return null;
  }
  const { name, source, row_count: rowCount, note } = value;
  if (
    typeof name === "string" &&
    typeof source === "string" &&
    typeof rowCount === "number" &&
    typeof note === "string"
  ) {
    return { name, source, rowCount, note };
  }
  return null;
}

function parseImport(value: unknown): ImportResult | null {
  if (!isObject(value) || !Array.isArray(value.tables)) {
    return null;
  }
  const { taken_at: takenAt, removed } = value;
  const tables = value.tables.map(parseImportedTable);
  if (typeof takenAt !== "string" || !isStringArray(removed)) {
    return null;
  }
  return tables.every((table) => table !== null) ? { takenAt, tables, removed } : null;
}

export function parseImportResult(value: unknown): ImportResult {
  const result = parseImport(value);
  if (result === null) {
    throw unexpected("the result of the import");
  }
  return result;
}

function isTls(value: unknown): value is Tls | null {
  return value === null || value === "verified" || value === "unverified" || value === "off";
}

export function parsePostgresStatus(value: unknown): PostgresStatus {
  if (isObject(value)) {
    const { configured, detail, tls, tables, schemas, last_import: last } = value;
    const lastImport = last === null ? null : parseImport(last);
    if (
      typeof configured === "boolean" &&
      typeof detail === "string" &&
      isTls(tls) &&
      isStringArray(tables) &&
      isStringArray(schemas) &&
      (last === null || lastImport !== null)
    ) {
      return { configured, detail, tls, tables, schemas, lastImport };
    }
  }
  throw unexpected("the Postgres settings");
}

/** The names of all uploaded datasets. */
export async function listDatasets(): Promise<string[]> {
  const body = await fetchJson("/api/datasets");
  if (isObject(body) && isStringArray(body.datasets)) {
    return body.datasets;
  }
  throw unexpected("the list of datasets");
}

/** One dataset's columns, row count and first rows. */
export async function getDataset(name: string): Promise<DatasetInfo> {
  return parseDatasetInfo(await fetchJson(`/api/datasets/${encodeURIComponent(name)}`));
}

/** Upload a data file. The server turns it into a table and describes it. */
export async function uploadDataset(file: File): Promise<DatasetInfo> {
  if (file.size > MAX_UPLOAD_BYTES) {
    throw new ApiError("The file is larger than 50 MB.", 413);
  }
  const form = new FormData();
  form.append("file", file);
  return parseDatasetInfo(await fetchJson("/api/datasets", { method: "POST", body: form }));
}

/** Can tables be imported from Postgres? The settings, without the URL, and the last import. */
export async function getPostgresStatus(): Promise<PostgresStatus> {
  return parsePostgresStatus(await fetchJson("/api/postgres"));
}

/**
 * Import the Postgres tables, or refresh them: the new snapshots replace all
 * the old ones at once. This can take a few minutes.
 */
export async function importPostgres(): Promise<ImportResult> {
  return parseImportResult(await fetchJson("/api/postgres/import", { method: "POST" }));
}

/** Remove every snapshot of a Postgres table. Uploaded files stay. */
export async function removeSnapshots(): Promise<string[]> {
  const body = await fetchJson("/api/postgres/snapshots", { method: "DELETE" });
  if (isObject(body) && isStringArray(body.removed)) {
    return body.removed;
  }
  throw unexpected("the removed snapshots");
}

/** Can the agent answer questions? If not, `detail` says why (for example, no API key). */
export async function getAgentStatus(): Promise<AgentStatus> {
  const body = await fetchJson("/api/agent/status");
  if (isObject(body) && typeof body.ready === "boolean" && typeof body.detail === "string") {
    return { ready: body.ready, detail: body.detail };
  }
  throw unexpected("the agent's status");
}

/**
 * Ask the agent a question, and get each of its steps as soon as it happens.
 *
 * This is an async generator: `for await (const event of askQuestion(...))`
 * receives the events one by one, while the agent is still working. The
 * backend's agent is a generator too (backend/app/agent/orchestrator.py), so
 * the same idea runs from Python all the way to the screen.
 *
 * @param signal Abort it to stop: the request is cancelled, and the server
 *     stops the agent after the step it is on.
 */
export async function* askQuestion(
  question: string,
  signal: AbortSignal,
): AsyncGenerator<AgentEvent> {
  const response = await fetch("/api/ask", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ question }),
    signal,
  });
  if (!response.ok) {
    throw await failure(response);
  }
  if (response.body === null) {
    throw new StreamError("The server sent an empty answer.");
  }
  for await (const message of readSse(response.body)) {
    const event = parseAgentEvent(JSON.parse(message.data));
    if (event === null) {
      throw new StreamError(`The server sent an unexpected "${message.event}" event.`);
    }
    yield event;
  }
}

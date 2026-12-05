"use client";

import { useEffect, useState } from "react";

import {
  getPostgresStatus,
  importPostgres,
  removeSnapshots,
  type ImportResult,
  type PostgresStatus,
} from "@/lib/api";
import { messageOf } from "@/lib/errors";

export interface Postgres {
  /** The settings and the last import, or null until the server has sent them. */
  status: PostgresStatus | null;
  error: string;
  /** What runs now, if anything. Only one at a time. */
  busy: "importing" | "removing" | null;
  /** What the last import or removal did, in a sentence. */
  done: string;
  runImport: () => void;
  remove: () => void;
}

/** "3 tables" or "1 table". */
export function countOf(count: number, word: string): string {
  return `${count.toLocaleString("en-US")} ${word}${count === 1 ? "" : "s"}`;
}

/** What an import did, in a sentence. */
export function importSummary(result: ImportResult): string {
  const removed = result.removed.length;
  const tables = `Imported ${countOf(result.tables.length, "table")}.`;
  return removed === 0 ? tables : `${tables} Removed ${countOf(removed, "older snapshot")}.`;
}

/**
 * Importing tables from Postgres: the settings, and the Import and Remove buttons.
 *
 * @param onChange Called after an import or a removal, which change the datasets.
 */
export function usePostgres(onChange: () => void): Postgres {
  const [status, setStatus] = useState<PostgresStatus | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState<Postgres["busy"]>(null);
  const [done, setDone] = useState("");

  useEffect(() => {
    let active = true;
    getPostgresStatus().then(
      (found) => {
        if (active) {
          setStatus(found);
        }
      },
      (reason: unknown) => {
        if (active) {
          setError(messageOf(reason));
        }
      },
    );
    return () => {
      active = false;
    };
  }, []);

  /** Run an import or a removal: one at a time, with its result or its error. */
  async function run(kind: "importing" | "removing", work: () => Promise<string>): Promise<void> {
    setBusy(kind);
    setError("");
    setDone("");
    try {
      setDone(await work());
      onChange();
    } catch (reason) {
      setError(messageOf(reason));
    } finally {
      setBusy(null);
    }
  }

  async function importTables(): Promise<string> {
    const result = await importPostgres();
    // The settings are there: the Import button needs them.
    setStatus((current) => current && { ...current, lastImport: result });
    return importSummary(result);
  }

  async function removeAll(): Promise<string> {
    return `Removed ${countOf((await removeSnapshots()).length, "snapshot")}.`;
  }

  return {
    status,
    error,
    busy,
    done,
    runImport: () => void run("importing", importTables),
    remove: () => void run("removing", removeAll),
  };
}

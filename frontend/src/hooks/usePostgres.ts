"use client";

import { useEffect, useState } from "react";

import {
  ApiError,
  getPostgresStatus,
  importPostgres,
  removeSnapshots,
  type ImportResult,
  type PostgresStatus,
} from "@/lib/api";
import { messageOf } from "@/lib/errors";

// Matches COOLDOWN_S in backend/app/postgres.py.
const IMPORT_COOLDOWN_MS = 15_000;

interface ImportWait {
  milliseconds: number;
  message?: string;
}

export interface Postgres {
  /** The settings and the last import, or null until the server has sent them. */
  status: PostgresStatus | null;
  error: string;
  /** What runs now, if anything. Only one at a time. */
  busy: "importing" | "removing" | null;
  /** What the last import or removal did, in a sentence. */
  done: string;
  importWait: ImportWait | null;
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

function importWaitFor(reason: unknown): ImportWait | null {
  if (!(reason instanceof ApiError) || reason.status !== 409) {
    return null;
  }
  const delay = /^An import just ended\. Try again in (\d+) seconds\.$/.exec(reason.message);
  if (delay !== null) {
    // The server rounds to the nearest second. Allow for that rounding.
    return {
      milliseconds: Math.min(IMPORT_COOLDOWN_MS, (Number(delay[1]) + 0.5) * 1_000),
      message: "Import will be available shortly.",
    };
  }
  if (reason.message === "An import is already running. Try again when it has finished.") {
    return { milliseconds: 2_000, message: "Another import is in progress." };
  }
  return null;
}

function useImportWait() {
  const [wait, setWait] = useState<ImportWait | null>(null);
  useEffect(() => {
    if (wait === null) {
      return;
    }
    const timeout = setTimeout(() => {
      setWait(null);
    }, wait.milliseconds);
    return () => {
      clearTimeout(timeout);
    };
  }, [wait]);
  return [wait, setWait] as const;
}

async function removeAll(): Promise<string> {
  return `Removed ${countOf((await removeSnapshots()).length, "snapshot")}.`;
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
  const [importWait, setImportWait] = useImportWait();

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
      const wait = kind === "importing" ? importWaitFor(reason) : null;
      if (wait === null) {
        setError(messageOf(reason));
      } else {
        setImportWait(wait);
      }
    } finally {
      setBusy(null);
    }
  }

  async function importTables(): Promise<string> {
    const result = await importPostgres();
    setImportWait({ milliseconds: IMPORT_COOLDOWN_MS });
    // The settings are there: the Import button needs them.
    setStatus((current) => current && { ...current, lastImport: result });
    return importSummary(result);
  }

  return {
    status,
    error,
    busy,
    done,
    importWait,
    runImport: () => void run("importing", importTables),
    remove: () => void run("removing", removeAll),
  };
}

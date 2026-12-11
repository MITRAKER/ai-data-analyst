"use client";

import { countOf, type Postgres } from "@/hooks/usePostgres";
import type { ImportResult, PostgresStatus } from "@/lib/api";

import styles from "./PostgresSection.module.css";

/** Import tables from Postgres: from where, how safely, the last import, and the buttons. */
export function PostgresSection({
  postgres,
  hasSnapshots,
}: {
  postgres: Postgres;
  hasSnapshots: boolean;
}) {
  const { status, error, busy, importWait, runImport } = postgres;
  const configured = status?.configured === true;
  return (
    <section className={styles.section} aria-label="Postgres">
      <div className={styles.header}>
        <div className={styles.summary}>
          <h3 className={styles.heading}>Postgres</h3>
          <Status postgres={postgres} hasSnapshots={hasSnapshots} />
        </div>
        {configured && (
          <button
            type="button"
            className={styles.primary}
            disabled={busy !== null || importWait !== null}
            onClick={runImport}
          >
            {hasSnapshots ? "Refresh" : "Import"}
          </button>
        )}
      </div>
      {configured && <Settings status={status} postgres={postgres} hasSnapshots={hasSnapshots} />}
      {status !== null && error !== "" && (
        <p className={styles.error} role="alert">
          {error}
        </p>
      )}
    </section>
  );
}

function Status({ postgres, hasSnapshots }: { postgres: Postgres; hasSnapshots: boolean }) {
  const { status, error } = postgres;
  if (status === null) {
    return (
      <p className={styles.muted}>
        {error === "" ? "Checking…" : `Can't check the settings. ${error}`}
      </p>
    );
  }
  if (!status.configured) {
    return (
      <p className={styles.muted}>
        {status.detail} To import tables from your own database, see .env.example.
      </p>
    );
  }
  return (
    <p className={styles.progress} aria-live="polite">
      {progress(postgres, hasSnapshots)}
    </p>
  );
}

/** What runs now, or what the last import or removal did. */
function progress({ busy, done, importWait, error }: Postgres, hasSnapshots: boolean): string {
  if (busy === "importing") {
    return "Importing…";
  }
  if (busy === "removing") {
    return "Removing the snapshots…";
  }
  if (error !== "") {
    return "";
  }
  return done === ""
    ? (importWait?.message ?? (hasSnapshots ? "Snapshots ready." : "Ready to import."))
    : done;
}

/** The settings from the server's environment: never the URL itself. */
function Settings({
  status,
  postgres,
  hasSnapshots,
}: {
  status: PostgresStatus;
  postgres: Postgres;
  hasSnapshots: boolean;
}) {
  const { busy, remove } = postgres;
  const tables =
    status.tables.length > 0
      ? status.tables.join(", ")
      : `the tables of trusted owners in ${status.schemas.join(", ")}`;
  return (
    <>
      {status.tls !== "verified" && (
        <p className={styles.warning}>
          {status.tls === "unverified"
            ? "TLS, but the certificate isn't checked"
            : "No TLS: the connection isn't encrypted"}
        </p>
      )}
      <details className={styles.details}>
        <summary>Details</summary>
        {status.tls === "verified" && <p className={styles.muted}>TLS, certificate checked</p>}
        <p className={styles.muted}>Tables: {tables}</p>
        {status.lastImport !== null && <LastImport result={status.lastImport} />}
        {hasSnapshots && (
          <button
            type="button"
            className={styles.secondary}
            disabled={busy !== null}
            onClick={remove}
          >
            Remove snapshots
          </button>
        )}
      </details>
    </>
  );
}

function LastImport({ result }: { result: ImportResult }) {
  // "2026-12-05T08:30:00+00:00" -> "2026-12-05 08:30 UTC": the server sends UTC.
  const taken = `${result.takenAt.slice(0, 16).replace("T", " ")} UTC`;
  return (
    <p className={styles.muted}>
      Last import: {taken}, {countOf(result.tables.length, "table")}.
    </p>
  );
}

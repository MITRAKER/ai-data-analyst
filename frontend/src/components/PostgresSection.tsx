"use client";

import { countOf, type Postgres } from "@/hooks/usePostgres";
import type { ImportResult, PostgresStatus, Tls } from "@/lib/api";

import styles from "./PostgresSection.module.css";

/** How the connection is protected, in words, and whether that is safe on any network. */
const TLS_LABELS: Record<Tls, { text: string; safe: boolean }> = {
  verified: { text: "TLS, certificate checked", safe: true },
  unverified: { text: "TLS, but the certificate isn't checked", safe: false },
  off: { text: "No TLS: the connection isn't encrypted", safe: false },
};

/** Import tables from Postgres: from where, how safely, the last import, and the buttons. */
export function PostgresSection({
  postgres,
  hasSnapshots,
}: {
  postgres: Postgres;
  hasSnapshots: boolean;
}) {
  const { status, error } = postgres;
  return (
    <section className={styles.section} aria-label="Postgres">
      <h3 className={styles.heading}>Postgres</h3>
      {status === null ? <Checking error={error} /> : <Settings status={status} />}
      {status?.configured === true && <Buttons postgres={postgres} hasSnapshots={hasSnapshots} />}
      {/* Always on the page, even empty: a screen reader then reads each new sentence. */}
      <p className={styles.progress} aria-live="polite">
        {progress(postgres)}
      </p>
      {status !== null && error !== "" && (
        <p className={styles.error} role="alert">
          {error}
        </p>
      )}
    </section>
  );
}

/**
 * Until the settings arrive. If they can't, say why, but quietly: the server
 * is most likely down, and the rest of the page says so already.
 */
function Checking({ error }: { error: string }) {
  return (
    <p className={styles.muted}>
      {error === "" ? "Checking…" : `Can't check the settings. ${error}`}
    </p>
  );
}

/** What runs now, or what the last import or removal did. */
function progress({ busy, done }: Postgres): string {
  if (busy === "importing") {
    return "Importing… This can take a few minutes.";
  }
  return busy === "removing" ? "Removing the snapshots…" : done;
}

/** The settings from the server's environment: never the URL itself. */
function Settings({ status }: { status: PostgresStatus }) {
  if (!status.configured) {
    return (
      <p className={styles.muted}>
        {status.detail} To import tables from your own database, see .env.example.
      </p>
    );
  }
  const tls = TLS_LABELS[status.tls ?? "off"];
  const tables =
    status.tables.length > 0
      ? status.tables.join(", ")
      : `the tables of trusted owners in ${status.schemas.join(", ")}`;
  return (
    <>
      <p className={tls.safe ? styles.muted : styles.warning}>{tls.text}</p>
      <p className={styles.muted}>Tables: {tables}</p>
      <LastImport result={status.lastImport} />
    </>
  );
}

function LastImport({ result }: { result: ImportResult | null }) {
  // The API remembers its imports only until it restarts, but the snapshots
  // stay in DuckDB's file. So none since then doesn't mean that there are none.
  if (result === null) {
    return <p className={styles.muted}>No import since the server started.</p>;
  }
  // "2026-12-05T08:30:00+00:00" -> "2026-12-05 08:30 UTC": the server sends UTC.
  const taken = `${result.takenAt.slice(0, 16).replace("T", " ")} UTC`;
  return (
    <p className={styles.muted}>
      Last import: {taken}, {countOf(result.tables.length, "table")}.
    </p>
  );
}

function Buttons({ postgres, hasSnapshots }: { postgres: Postgres; hasSnapshots: boolean }) {
  const { busy, runImport, remove } = postgres;
  return (
    <div className={styles.buttons}>
      <button type="button" className={styles.primary} disabled={busy !== null} onClick={runImport}>
        {hasSnapshots ? "Refresh" : "Import"}
      </button>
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
    </div>
  );
}

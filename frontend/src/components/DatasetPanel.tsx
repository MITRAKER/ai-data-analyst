"use client";

import type { ChangeEvent } from "react";

import { PostgresSection } from "@/components/PostgresSection";
import { ResultTable } from "@/components/ResultTable";
import type { Datasets } from "@/hooks/useDatasets";
import type { Postgres } from "@/hooks/usePostgres";
import { SNAPSHOT_PREFIX, type DatasetInfo } from "@/lib/api";

import styles from "./DatasetPanel.module.css";

const FILE_PICKERS = [
  { label: "Upload CSV / TSV", accept: ".csv,.tsv" },
  { label: "Upload JSON / JSONL", accept: ".json,.jsonl,.ndjson" },
];

/**
 * The datasets, file upload options, importing from Postgres, and details of the
 * chosen dataset.
 */
export function DatasetPanel({ datasets, postgres }: { datasets: Datasets; postgres: Postgres }) {
  const { names, selected, error, uploading, upload } = datasets;
  const hasSnapshots = names?.some((name) => name.startsWith(SNAPSHOT_PREFIX)) ?? false;

  function onFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    event.target.value = ""; // so that choosing the same file again works too
    if (file) {
      upload(file);
    }
  }

  return (
    <aside className={styles.panel} aria-label="Datasets">
      <div className={styles.head}>
        <h2 className={styles.heading}>Datasets</h2>
        <div className={styles.uploads} role="group" aria-label="Upload data files">
          {FILE_PICKERS.map(({ label, accept }) => (
            <label className={styles.upload} aria-disabled={uploading} key={label}>
              {label}
              <input
                type="file"
                accept={accept}
                className="visually-hidden"
                disabled={uploading}
                onChange={onFile}
              />
            </label>
          ))}
        </div>
        <p className={styles.progress} aria-live="polite">
          {uploading ? "Uploading…" : ""}
        </p>
      </div>
      <PostgresSection postgres={postgres} hasSnapshots={hasSnapshots} />
      {error !== "" && (
        <p className={styles.error} role="alert">
          {error}
        </p>
      )}
      <NameList datasets={datasets} />
      {selected && <DatasetDetails info={selected} />}
    </aside>
  );
}

/** A button for each dataset, or why there are none to show. */
function NameList({ datasets }: { datasets: Datasets }) {
  const { names, selected, error, select } = datasets;
  if (names === null) {
    // Still loading. (If loading failed, the error above says so.)
    return error === "" ? <p className={styles.muted}>Loading datasets…</p> : null;
  }
  if (names.length === 0) {
    return <p className={styles.muted}>No datasets yet.</p>;
  }
  return (
    <ul className={styles.list}>
      {names.map((name) => (
        <li key={name}>
          <button
            type="button"
            className={styles.item}
            aria-pressed={selected?.name === name}
            onClick={() => {
              select(name);
            }}
          >
            {name}
            {/* The space keeps the words apart when a screen reader reads the button. */}
            {name.startsWith(SNAPSHOT_PREFIX) && (
              <>
                {" "}
                <span className={styles.badge}>Postgres</span>
              </>
            )}
          </button>
        </li>
      ))}
    </ul>
  );
}

function DatasetDetails({ info }: { info: DatasetInfo }) {
  return (
    <section className={styles.details} aria-label={`Details of ${info.name}`}>
      <h3 className={styles.name}>{info.name}</h3>
      <p className={styles.muted}>
        {info.rowCount.toLocaleString("en-US")} rows, {info.columns.length} columns
      </p>
      {info.note !== "" && <p className={styles.note}>{info.note}</p>}
      <ul className={styles.columns}>
        {info.columns.map((column) => (
          <li key={column.name}>
            <span>{column.name}</span>
            <span className={styles.type}>{column.type}</span>
          </li>
        ))}
      </ul>
      <h4 className={styles.subheading}>First rows</h4>
      <ResultTable columns={info.columns.map((column) => column.name)} rows={info.sample} />
    </section>
  );
}

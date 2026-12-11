"use client";

import { useEffect, useRef, type ReactNode } from "react";

import { TurnView } from "@/components/TurnView";
import type { Turn } from "@/lib/conversation";

import styles from "./ConversationView.module.css";

/** Suggested reports, including examples that work with data/sample_sales.csv. */
export const SUGGESTIONS = [
  "Which region brought in the most revenue?",
  "Show the monthly revenue as a line chart.",
  "Choose a chart that explains the main pattern in the selected data.",
];

/** How close to the bottom (in pixels) still counts as "at the bottom". */
const PINNED_DISTANCE = 80;

interface Props {
  banner: ReactNode;
  turns: Turn[];
  /** Are there datasets? null until the server has answered. */
  hasData: boolean | null;
  canAsk: boolean;
  /** Ask a suggested question. `fromKeyboard`: the button was pressed with Enter or Space. */
  onAsk: (question: string, fromKeyboard: boolean) => void;
}

/**
 * All questions and answers. While the agent works, the view follows the new
 * steps, unless the user has scrolled up to read something.
 */
export function ConversationView({ banner, turns, hasData, canAsk, onAsk }: Props) {
  const box = useRef<HTMLDivElement>(null);
  const pinned = useRef(true);
  const lastId = useRef(turns.at(-1)?.id);

  useEffect(() => {
    const element = box.current;
    // A new question: always show it. (Compare ids, not the number of
    // questions: that stops growing once MAX_TURNS questions are kept.)
    const newest = turns.at(-1)?.id;
    if (newest !== lastId.current) {
      pinned.current = true;
    }
    lastId.current = newest;
    if (element && pinned.current) {
      element.scrollTop = element.scrollHeight;
    }
  }, [turns]);

  function onScroll() {
    const element = box.current;
    if (element) {
      const distance = element.scrollHeight - element.scrollTop - element.clientHeight;
      pinned.current = distance < PINNED_DISTANCE;
    }
  }

  return (
    <div ref={box} className={styles.scroll} onScroll={onScroll}>
      <div className={styles.column}>
        {banner}
        {turns.length === 0 ? (
          <EmptyState hasData={hasData} canAsk={canAsk} onAsk={onAsk} />
        ) : (
          <ol className={styles.turns} aria-label="Questions and answers">
            {turns.map((turn) => (
              <TurnView key={turn.id} turn={turn} />
            ))}
          </ol>
        )}
      </div>
    </div>
  );
}

function EmptyState({ hasData, canAsk, onAsk }: Omit<Props, "banner" | "turns">) {
  if (hasData === null) {
    return null; // still loading: show neither the welcome nor the questions
  }
  if (!hasData) {
    return (
      <div className={styles.empty}>
        <h2>Start with some data</h2>
        <p>
          Upload a data file on the left. To try the app, use <code>data/sample_sales.csv</code>{" "}
          from this project: 2,000 orders from 2025.
        </p>
      </div>
    );
  }
  return (
    <div className={styles.empty}>
      <h2>Ask a question</h2>
      <p>Ask for a comparison, a trend, or a chart based on your data.</p>
      <ul className={styles.suggestions}>
        {SUGGESTIONS.map((question) => (
          <li key={question}>
            <button
              type="button"
              disabled={!canAsk}
              onClick={(event) => {
                onAsk(question, event.detail === 0); // 0 clicks: a key pressed it
              }}
            >
              {question}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

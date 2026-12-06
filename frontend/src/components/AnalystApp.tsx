"use client";

import { useRef } from "react";

import { ConversationView } from "@/components/ConversationView";
import { DatasetPanel } from "@/components/DatasetPanel";
import { QuestionForm } from "@/components/QuestionForm";
import { StatusBanner } from "@/components/StatusBanner";
import { useAgentStatus } from "@/hooks/useAgentStatus";
import { useConversation } from "@/hooks/useConversation";
import { useDatasets } from "@/hooks/useDatasets";
import { usePostgres } from "@/hooks/usePostgres";

import styles from "./AnalystApp.module.css";

/** The whole app: datasets on the left, the conversation on the right. */
export function AnalystApp() {
  const datasets = useDatasets();
  const postgres = usePostgres(datasets.refresh);
  const conversation = useConversation();
  const agent = useAgentStatus();
  const questionBox = useRef<HTMLTextAreaElement>(null);
  // null until the list of datasets has arrived
  const hasData = datasets.names === null ? null : datasets.names.length > 0;
  const canAsk = agent.kind === "ready" && hasData === true;

  function askSuggestion(question: string, fromKeyboard: boolean) {
    conversation.ask(question);
    // The suggestions disappear with the first question, and the keyboard
    // focus would be lost with the button that had it. Not after a click or a
    // tap, though: on a phone, the focus in the box would open the keyboard.
    if (fromKeyboard) {
      questionBox.current?.focus();
    }
  }

  return (
    <div className={styles.shell}>
      <header className={styles.header}>
        <h1 className={styles.title}>AI Data Analyst</h1>
        <span className={styles.tagline}>Ask questions about your data in plain English.</span>
      </header>
      <DatasetPanel datasets={datasets} postgres={postgres} />
      <main className={styles.main}>
        <ConversationView
          banner={<StatusBanner agent={agent} />}
          turns={conversation.turns}
          hasData={hasData}
          canAsk={canAsk && !conversation.busy}
          onAsk={askSuggestion}
        />
        <div className={styles.footer}>
          <div className={styles.column}>
            <QuestionForm
              canAsk={canAsk}
              busy={conversation.busy}
              onAsk={conversation.ask}
              onStop={conversation.stop}
              inputRef={questionBox}
            />
          </div>
        </div>
      </main>
    </div>
  );
}

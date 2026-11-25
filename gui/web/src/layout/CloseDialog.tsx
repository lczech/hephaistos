// The question before closing what would lose something: one at a time, mounted once by the
// Workbench, a modal question (`components/Dialog`), which keeps the focus within, so that keys
// run nothing behind it, and takes Escape as Cancel. What it says and offers is the question of
// the kind of loss (`CloseQuestion`), which the Views give, as the Layout knows no kind of View.

import { useEffect, useSyncExternalStore } from "react";
import { Button } from "react-aria-components";
import controls from "../components/controls.module.css";
import { Dialog } from "../components/Dialog";
import type { CloseQuestion, Lost } from "../views/index";
import styles from "./layout.module.css";

/** What the user chose: one of the answers of the question, or "cancel", to close nothing. */
export type CloseAnswer = string;

interface Asked {
  question: CloseQuestion;
  lost: readonly Lost[];
  answer: (answer: CloseAnswer) => void;
}

let asked: Asked | undefined;
const listeners = new Set<() => void>();

function changed(): void {
  for (const listener of listeners) listener();
}

/** Asks what to do before closing what would lose `lost`; a question asked while another is
 * open is cancelled. */
export function askToClose(question: CloseQuestion, lost: readonly Lost[]): Promise<CloseAnswer> {
  if (asked) return Promise.resolve("cancel");
  return new Promise((resolve) => {
    asked = {
      question,
      lost,
      answer: (answer) => {
        asked = undefined;
        changed();
        resolve(answer);
      },
    };
    changed();
  });
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function CloseDialog() {
  const current = useSyncExternalStore(subscribe, () => asked);
  // Gone, e.g. with the Workbench: what it asked closes nothing.
  useEffect(() => () => asked?.answer("cancel"), []);
  const lost = current?.lost ?? [];
  const several = lost.length > 1;
  const focused = current?.question.focused;
  return (
    <Dialog
      isOpen={current !== undefined}
      title={current?.question.title(lost) ?? ""}
      onCancel={() => current?.answer("cancel")}
      buttons={
        <>
          {current?.question.answers.map(({ id, label, several: labelSeveral }) => (
            <Button
              key={id}
              className={controls.action}
              autoFocus={focused === id}
              onPress={() => current.answer(id)}
            >
              {several ? labelSeveral : label}
            </Button>
          ))}
          <Button
            className={controls.action}
            autoFocus={focused === "cancel"}
            onPress={() => current?.answer("cancel")}
          >
            Cancel
          </Button>
        </>
      }
    >
      {several && (
        <ul className={styles.questionList}>
          {lost.map(({ key, label, detail }) => (
            <li key={key}>
              {label}
              {detail && <span className={styles.questionDetail}> {detail}</span>}
            </li>
          ))}
        </ul>
      )}
      {!several && lost[0]?.detail && <p className={styles.questionDetail}>{lost[0].detail}</p>}
      {current && <p>{current.question.text(lost)}</p>}
    </Dialog>
  );
}

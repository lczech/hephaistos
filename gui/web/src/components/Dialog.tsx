// A modal question, as React Aria makes it (`ModalOverlay`, `Modal`, `Dialog`): over the dimmed
// page, keeping the focus within, Escape cancelling, and clicks outside doing nothing.

import type { ReactNode } from "react";
import { Dialog as AriaDialog, Heading, Modal, ModalOverlay } from "react-aria-components";
import styles from "./Dialog.module.css";

interface DialogProps {
  isOpen: boolean;
  /** What it asks. */
  title: ReactNode;
  /** Escape: closes it, answering nothing. */
  onCancel: () => void;
  /** Its buttons, in their order, each with what it does; one focused first (`autoFocus`). */
  buttons: ReactNode;
  /** What it says between its title and its buttons: naming them, as docs/style.md says. */
  children?: ReactNode;
}

/** A question the user answers before going on, by the buttons the caller gives. */
export function Dialog({ isOpen, title, onCancel, buttons, children }: DialogProps) {
  return (
    <ModalOverlay
      className={styles.overlay}
      isOpen={isOpen}
      isDismissable={false}
      onOpenChange={(open) => {
        if (!open) onCancel();
      }}
    >
      <Modal className={styles.modal}>
        <AriaDialog role="alertdialog" className={styles.dialog}>
          <Heading slot="title" className={styles.title}>
            {title}
          </Heading>
          {children}
          <div className={styles.buttons}>{buttons}</div>
        </AriaDialog>
      </Modal>
    </ModalOverlay>
  );
}

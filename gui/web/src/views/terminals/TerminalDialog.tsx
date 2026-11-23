import { useState } from "react";
import {
  Button,
  Dialog,
  Form,
  Heading,
  Input,
  Label,
  Modal,
  ModalOverlay,
  TextField,
} from "react-aria-components";
import { ApiError } from "../../api/client";
import controls from "../../components/controls.module.css";
import styles from "./TerminalDialog.module.css";

/** What a dialog of the Terminals View asks: a new name, or whether to close. `onDone` is done
 * once it resolves; a refusal it throws shows in the dialog, which stays. */
export type Asked =
  | { kind: "rename"; name: string; onDone: (name: string) => Promise<unknown> }
  | { kind: "close"; name: string; running: string; onDone: () => void };

/** What runs in a Terminal whose close only at its prompt was refused (409), as the Server says
 * it, e.g. "vim is running in api"; else null. */
export function runningIn(error: unknown): string | null {
  return error instanceof ApiError && error.status === 409 ? error.message : null;
}

interface Props {
  asked: Asked;
  onClose: () => void;
}

/** A dialog over the View: renaming a Terminal, or closing one while a program runs in it. */
export function TerminalDialog({ asked, onClose }: Props) {
  return (
    <ModalOverlay
      className={styles.overlay}
      isOpen
      isDismissable
      onOpenChange={(open) => open || onClose()}
    >
      <Modal className={styles.modal}>
        {asked.kind === "rename" ? (
          <Renaming asked={asked} onClose={onClose} />
        ) : (
          <Dialog className={styles.dialog} role="alertdialog">
            <Heading slot="title" className={styles.title}>
              Close {asked.name}?
            </Heading>
            <p>{asked.running}; closing ends it.</p>
            <div className={styles.buttons}>
              <Button className={controls.action} autoFocus onPress={onClose}>
                Cancel
              </Button>
              <Button
                className={controls.action}
                onPress={() => {
                  asked.onDone();
                  onClose();
                }}
              >
                Close terminal
              </Button>
            </div>
          </Dialog>
        )}
      </Modal>
    </ModalOverlay>
  );
}

function Renaming({
  asked,
  onClose,
}: {
  asked: Extract<Asked, { kind: "rename" }>;
  onClose: () => void;
}) {
  const [name, setName] = useState(asked.name);
  const [refused, setRefused] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const wanted = name.trim();
  return (
    <Dialog className={styles.dialog}>
      <Form
        onSubmit={(event) => {
          event.preventDefault();
          if (wanted === "" || wanted === asked.name || busy) return;
          setBusy(true);
          asked.onDone(wanted).then(onClose, (error: unknown) => {
            setRefused(error instanceof Error ? error.message : String(error));
            setBusy(false);
          });
        }}
      >
        <Heading slot="title" className={styles.title}>
          Rename {asked.name}
        </Heading>
        <TextField
          autoFocus
          value={name}
          onChange={setName}
          onFocus={(event) => (event.target as HTMLInputElement).select()}
          className={styles.field}
        >
          <Label>New name</Label>
          <Input className={controls.field} />
        </TextField>
        {refused && (
          <p className={styles.refused} role="alert">
            {refused}
          </p>
        )}
        <div className={styles.buttons}>
          <Button className={controls.action} onPress={onClose}>
            Cancel
          </Button>
          <Button
            className={controls.action}
            type="submit"
            isDisabled={wanted === "" || wanted === asked.name || busy}
          >
            Rename
          </Button>
        </div>
      </Form>
    </Dialog>
  );
}

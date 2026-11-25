import { useState } from "react";
import {
  Button,
  Dialog,
  FieldError,
  Form,
  Heading,
  Input,
  Label,
  Modal,
  ModalOverlay,
  TextField,
} from "react-aria-components";
import { ApiError } from "../../api/client";
import { useTerminalActions } from "../../api/queries";
import controls from "../../components/controls.module.css";
import styles from "./TerminalDialog.module.css";

/** What a dialog of the Terminals View asks: a new name for the Terminal `id`, which it gives,
 * showing a refusal and staying; or whether to close, which `onDone` does. */
export type Asked =
  | { kind: "rename"; id: string; name: string }
  | { kind: "close"; name: string; running: string; onDone: () => void };

/** What runs in a Terminal whose close only at its prompt was refused (409), as the Server says
 * it, e.g. "'vim' is running in api"; else null. */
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
            <p>{asked.running}.</p>
            {/* Naming its buttons, as docs/style.md says of questions. */}
            <p>"Close terminal" ends what is running in it.</p>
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
  const rename = useTerminalActions().rename;
  const wanted = name.trim();
  const idle = wanted === "" || wanted === asked.name || rename.isPending;
  return (
    <Dialog className={styles.dialog}>
      {/* "aria": a name left empty only disables Rename, without a message of the browser. */}
      <Form
        validationBehavior="aria"
        validationErrors={rename.error ? { name: rename.error.message } : undefined}
        onSubmit={(event) => {
          event.preventDefault();
          if (!idle) rename.mutate({ id: asked.id, name: wanted }, { onSuccess: onClose });
        }}
      >
        <Heading slot="title" className={styles.title}>
          Rename {asked.name}
        </Heading>
        <TextField
          name="name"
          isRequired
          autoFocus
          value={name}
          onChange={setName}
          onFocus={(event) => (event.target as HTMLInputElement).select()}
          className={styles.field}
        >
          <Label>New name</Label>
          <Input className={controls.field} />
          <FieldError className={styles.refused} />
        </TextField>
        <div className={styles.buttons}>
          <Button className={controls.action} onPress={onClose}>
            Cancel
          </Button>
          <Button className={controls.action} type="submit" isDisabled={idle}>
            Rename
          </Button>
        </div>
      </Form>
    </Dialog>
  );
}

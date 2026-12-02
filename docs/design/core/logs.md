# Logs

What hephaistos logs about itself, and how ([ADR 003](../../decisions/003-core.md)).
`hephaistos log show` reads the log ([commands](../cli/commands.md#log)).

## Records

Logging uses the standard library's `logging`.
Each record is one line of JSON with:
- `at`, in UTC;
- `level`;
- `process`: `cli` or `daemon`;
- `pid`;
- `logger`;
- `message`;
- its extra fields;
- `error`, with a traceback.

## Secrets

No secret this process knows reaches a log: the token of the Server, the current one and each this process read before, becomes `…` in every value of a record and the name of each field, nested ones and what JSON writes as text too, its message and traceback included, whichever logger made it (`JsonFormatter`, `core/utils/redaction.py`).
Secrets shorter than 16 characters are not hidden so: an owner may set any token, and a short one, as a word, would hide other text too.
What a record quotes of something unexpected, at most 200 characters (`logs.excerpt`), is redacted before it is cut, so that the cut leaves no part of a secret.
An exception that nothing caught, in any thread, is logged, and reaches stderr once, redacted: as its record where the log is shown there, else as Python writes it (`_log_uncaught`).
What a failed program wrote (`processes.failure_text`), the messages of `GitError`, every error the Server answers (`error_response`) and each reason it closes a WebSocket with (`close_reason`, in `daemon/server/errors.py`) are redacted so too.
The secrets are read without a lock, as a tuple that `hide` replaces whole: redacting runs while logging, where a lock could be taken again by the same thread and never released.

A URL is redacted only where it is held as one, by the parser of its language, never found in free text: the remotes kept in the database without their credentials (`git.without_credentials`, `urlsplit`), the query of a request the Server logs ([server](../daemon/server.md)), and a link the Desktop could not open (`gui/shared/redaction.ts`, `URL`), the last two with each `token` as `…`.
Credentials in a remote are the user's own, set in git: git's own output, e.g. an error naming the remote, keeps them.
`gui/shared/redaction.json` holds the cases on which both parsers agree.

Each record is one write in append mode, so processes writing at once need no lock.
A write that fails, or is cut short, as write(2) may, e.g. when the disk is full, loses its record, a partial line staying; the process goes on logging, its next write starting with a LF, which ends that half line rather than writing on after it, and the first write that succeeds again is followed by a WARNING of how many records were lost since when.
Files are never rewritten.
The first record of a day deletes the files older than `log.retention_days` (30).

## Levels

- INFO: each run's start (its arguments) and end (outcome, duration), and each Event committed.
- WARNING: expected failures caught per unit, e.g. git failing for one Checkout, and transactions rolled back.
- ERROR: unexpected exceptions, with their traceback.
- DEBUG: git calls, transactions, fallbacks taken, and each Checkout observed.

Records never hold git's output, payloads or file contents.

`log.level` sets the level (default `info`).
`--debug`, anywhere in a command, logs that run at DEBUG and also shows its records on stderr.

## Failures

Failures are caught per unit of work, logged, and the rest goes on.
A unit is a Checkout; later also a sync or a request.
A run logs any other failure and ends; the CLI then prints `error: unexpected …` and where the details are.
Exceptions that end a thread are logged too.
Logging is best effort: if the file cannot be written, the command warns and goes on.

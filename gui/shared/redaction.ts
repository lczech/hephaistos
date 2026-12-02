// Links as they may be shown or logged: parsed by `URL`, never scanned as text. Credentials are
// left out as `without_credentials` in src/hephaistos/core/utils/git.py leaves them out, tested
// with the same cases (redaction.json); the value of a parameter `token` of the query or the
// fragment becomes `…`, as the Server logs a query.

const MASK = "…";

/** Whether a parameter, by its name as `URLSearchParams` decodes it, is a token. */
function isToken(name: string): boolean {
  return name.trim().toLowerCase() === "token";
}

/** Parameters as shown, decoded, each `token` as `…`; as given where none is a token. */
function shown(given: string, prefix: "?" | "#"): string {
  const pairs = [...new URLSearchParams(given.slice(1))];
  if (!pairs.some(([name]) => isToken(name))) return given;
  return `${prefix}${pairs.map(([name, value]) => `${name}=${isToken(name) ? MASK : value}`).join("&")}`;
}

/**
 * `url` as it may be shown: without the user information of HTTP(S), where a user name may be
 * a token, nor the password of others, and each `token` of its query or fragment as `…`.
 * Undefined for what `URL` cannot read, which is then not shown at all.
 */
export function redactedUrl(url: string): string | undefined {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return undefined;
  }
  const { protocol, username, host, pathname, search, hash } = parsed;
  const http = protocol === "http:" || protocol === "https:";
  const authority = parsed.href.startsWith(`${protocol}//`)
    ? `//${!http && username ? `${username}@` : ""}${host}`
    : "";
  return `${protocol}${authority}${pathname}${shown(search, "?")}${shown(hash, "#")}`;
}

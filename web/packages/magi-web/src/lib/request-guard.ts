const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);
const PRIVATE_SUFFIXES = [".localhost", ".local", ".lan", ".home.arpa", ".internal", ".test"];

export interface RequestParts {
  method: string;
  headers: Pick<Headers, "get">;
}

function hostOf(origin: string): string | null {
  try {
    return new URL(origin).host;
  } catch {
    return null;
  }
}

export function isForeignWrite({ method, headers }: RequestParts): boolean {
  if (SAFE_METHODS.has(method.toUpperCase())) return false;
  const site = headers.get("sec-fetch-site");
  if (site) return site !== "same-origin" && site !== "none";
  const origin = headers.get("origin");
  if (!origin) return false;
  const sender = hostOf(origin);
  return (
    sender === null ||
    (sender !== headers.get("host") && sender !== headers.get("x-forwarded-host"))
  );
}

export function isLocalHost(host: string | null, trusted: readonly string[] = []): boolean {
  const name = hostOf(`http://${host ?? ""}`)
    ?.replace(/:\d+$/, "")
    .replace(/\.$/, "");
  if (!name) return false;
  if (name.startsWith("[") || /^\d+\.\d+\.\d+\.\d+$/.test(name)) return true;
  return (
    !name.includes(".") ||
    PRIVATE_SUFFIXES.some((suffix) => name.endsWith(suffix)) ||
    trusted.includes(name)
  );
}

export function parseTrustedHosts(value: string | undefined): string[] {
  return (value ?? "")
    .split(",")
    .map((name) => name.trim().toLowerCase())
    .filter(Boolean);
}

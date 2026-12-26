import os from "node:os";
import path from "node:path";

export const PRIVATE_DIR_MODE = 0o700;
export const PRIVATE_FILE_MODE = 0o600;

function magiHome(): string {
  const configured = process.env.MAGI_HOME;
  if (!configured) return path.join(os.homedir(), ".magi");
  return path.resolve(configured.replace(/^~(?=\/|$)/, os.homedir()));
}

export function defaultStorageDir(name: string): string {
  return path.join(magiHome(), "web", name);
}

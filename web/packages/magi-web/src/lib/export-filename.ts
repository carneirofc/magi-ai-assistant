const MAX_LENGTH = 40;

export function safeFilename(title: string): string {
  return title.replace(/\W+/g, "-").replace(/^-|-$/g, "").slice(0, MAX_LENGTH) || "chat";
}

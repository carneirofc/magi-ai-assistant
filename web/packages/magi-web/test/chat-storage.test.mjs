import assert from "node:assert/strict";
import os from "node:os";
import path from "node:path";
import { afterEach, test } from "node:test";

import { safeFilename } from "../src/lib/export-filename.ts";
import { defaultStorageDir } from "../src/lib/storage-dir.ts";

const originalHome = process.env.MAGI_HOME;

afterEach(() => {
  if (originalHome === undefined) delete process.env.MAGI_HOME;
  else process.env.MAGI_HOME = originalHome;
});

test("chats default to the user's own magi folder", () => {
  delete process.env.MAGI_HOME;
  assert.equal(defaultStorageDir("chat-blobs"), path.join(os.homedir(), ".magi/web/chat-blobs"));
});

test("MAGI_HOME moves the default folder", () => {
  process.env.MAGI_HOME = "/srv/magi";
  assert.equal(defaultStorageDir("chat-history"), "/srv/magi/web/chat-history");
  process.env.MAGI_HOME = "~/bots";
  assert.equal(defaultStorageDir("chat-history"), path.join(os.homedir(), "bots/web/chat-history"));
});

test("export names stay readable and bounded", () => {
  assert.equal(safeFilename("  Trip: plans & notes!  "), "Trip-plans-notes");
  assert.equal(safeFilename("???"), "chat");
  assert.equal(safeFilename("x".repeat(90)).length, 40);
});

test("a title full of dashes is cleaned quickly", () => {
  const started = performance.now();
  assert.equal(safeFilename(`a${"-".repeat(200_000)}b`), "a-b");
  assert.ok(performance.now() - started < 1_000);
});

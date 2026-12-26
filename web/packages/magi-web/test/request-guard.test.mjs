import assert from "node:assert/strict";
import { test } from "node:test";

import { isForeignWrite, isLocalHost, parseTrustedHosts } from "../src/lib/request-guard.ts";
import { servedMediaHeaders } from "../src/lib/served-media.ts";

const write = (headers) => isForeignWrite({ method: "POST", headers: new Headers(headers) });

test("writes from other sites are foreign", () => {
  assert.equal(write({ "sec-fetch-site": "cross-site" }), true);
  assert.equal(write({ "sec-fetch-site": "same-site" }), true);
  assert.equal(write({ host: "10.0.0.2:3000", origin: "https://example.com" }), true);
  assert.equal(write({ host: "localhost:3000", origin: "null" }), true);
});

test("the app's own writes and non-browser clients pass", () => {
  assert.equal(write({ "sec-fetch-site": "same-origin", origin: "https://x.example" }), false);
  assert.equal(write({ host: "10.0.0.2:3000", origin: "http://10.0.0.2:3000" }), false);
  assert.equal(
    write({ host: "web:3000", "x-forwarded-host": "m.lan", origin: "http://m.lan" }),
    false,
  );
  assert.equal(write({ host: "localhost:3000" }), false);
});

test("reads are never foreign writes", () => {
  const headers = new Headers({ "sec-fetch-site": "cross-site" });
  assert.equal(isForeignWrite({ method: "GET", headers }), false);
});

test("only names public DNS cannot claim are local", () => {
  for (const host of ["localhost:3000", "192.168.1.4:3000", "[::1]:3000", "web:3000", "pc.lan"]) {
    assert.equal(isLocalHost(host), true, host);
  }
  for (const host of ["rebound.example.com:3000", "127.0.0.1.example.com", "", null]) {
    assert.equal(isLocalHost(host), false, String(host));
  }
  assert.equal(isLocalHost("magi.example.com", parseTrustedHosts(" Magi.example.com, b ")), true);
});

test("active content is downloaded, passive media is shown", () => {
  for (const type of ["text/html", "application/pdf", "TEXT/HTML; charset=x"]) {
    const headers = servedMediaHeaders(type);
    assert.equal(headers["Content-Type"], "application/octet-stream", type);
    assert.equal(headers["Content-Disposition"], "attachment", type);
  }
  const svg = servedMediaHeaders("image/svg+xml");
  assert.equal(svg["Content-Type"], "image/svg+xml");
  assert.equal(svg["Content-Disposition"], "attachment");
  assert.equal(servedMediaHeaders("image/png")["Content-Type"], "image/png");
  assert.equal(servedMediaHeaders("audio/ogg; codecs=opus")["Content-Type"], "audio/ogg");
});

// Login: compare the posted password against ADMIN_PASSWORD (server-side), and on
// match set the signed httpOnly session cookie. No accounts, one operator.

import { createHash, timingSafeEqual } from "node:crypto";

import { cookies } from "next/headers";
import { NextResponse } from "next/server";

import { session, signSession } from "../../lib/session";

const WINDOW_MS = 60_000;
const MAX_FAILURES_PER_WINDOW = 20;
let failures: number[] = [];

function tooManyFailures(): boolean {
  const since = Date.now() - WINDOW_MS;
  failures = failures.filter((at) => at > since);
  return failures.length >= MAX_FAILURES_PER_WINDOW;
}

function samePassword(given: string, expected: string): boolean {
  const digest = (text: string) => createHash("sha256").update(text).digest();
  return timingSafeEqual(digest(given), digest(expected));
}

export async function POST(req: Request) {
  const expected = process.env.ADMIN_PASSWORD;
  // No password configured → the tool is open; there is nothing to check and no
  // session to sign, just send them into the app.
  if (!expected) {
    return NextResponse.redirect(new URL("/knowledge", req.url), { status: 303 });
  }

  if (tooManyFailures()) {
    return new NextResponse("too many failed sign-ins; try again in a minute", { status: 429 });
  }

  const form = await req.formData();
  const password = String(form.get("password") ?? "");
  if (!samePassword(password, expected)) {
    failures.push(Date.now());
    const url = new URL("/login?error=1", req.url);
    return NextResponse.redirect(url, { status: 303 });
  }

  const jar = await cookies();
  jar.set(session.cookieName, await signSession(), {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.NODE_ENV === "production",
    path: "/",
    maxAge: session.ttlSeconds,
  });

  return NextResponse.redirect(new URL("/knowledge", req.url), { status: 303 });
}

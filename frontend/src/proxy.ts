import { randomBytes } from "node:crypto";
import { NextRequest, NextResponse } from "next/server";
import { backendOwnsPath, workspaceMode } from "./lib/server-origin";
import { isUnknownPagePath } from "./lib/known-routes.ts";

export function proxy(request: NextRequest) {
  // The app defines no Server Actions. Requests carrying the action header are
  // scanners (production, 8 Nov 2026: 30 "Failed to find Server Action" errors in
  // one second next to /.env and laravel.log probes); answer them here quietly.
  if (request.headers.has("next-action")) {
    return new NextResponse(null, { status: 404, headers: { "Cache-Control": "no-store" } });
  }
  // The retained workspace owns its CSP and installed service worker. Applying a
  // Next nonce to its independent HTML would disable its scripts and lock users out.
  if (backendOwnsPath(request.nextUrl.pathname, workspaceMode() === "legacy")) {
    const response = NextResponse.next();
    if (!request.nextUrl.pathname.startsWith("/app-assets/")) {
      response.headers.set("Cache-Control", "private, no-store, max-age=0, must-revalidate");
      response.headers.set("X-Robots-Tag", "noindex, nofollow, noarchive, nosnippet");
    }
    return response;
  }
  // Unknown addresses: a real 404, answered before any page starts streaming.
  if (isUnknownPagePath(request.nextUrl.pathname)) return notFoundResponse();
  const nonce = randomBytes(24).toString("base64");
  const development = process.env.NODE_ENV === "development";
  const policy = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${development ? " 'unsafe-eval'" : ""}`,
    // React charts use inline style attributes; scripts remain nonce-only.
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:", "font-src 'self'", "connect-src 'self'",
    "object-src 'none'", "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'",
  ].join("; ");
  const requestHeaders = new Headers(request.headers);
  // Always replace incoming nonce/CSP headers; a caller cannot choose our trust token.
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", policy);
  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", policy);
  response.headers.set("Cache-Control", "private, no-store, max-age=0");
  return response;
}

const notFoundHtml = `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>Page not found · SignalRankAI</title><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0f14;color:#e6edf3;
font:16px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;padding:16px}
main{max-width:520px}span{font:600 12px/1 ui-monospace,monospace;letter-spacing:.08em;color:#8b98a5}
h1{font-size:28px;margin:12px 0}p{color:#aab4be}a{display:inline-block;margin:8px 12px 0 0;padding:10px 16px;
border-radius:8px;border:1px solid #2b3642;color:#e6edf3;text-decoration:none}a.primary{background:#2f81f7;border-color:#2f81f7}
</style></head><body><main><span>404</span><h1>This page is unavailable.</h1>
<p>The address may have changed. Private signal and broker references are not exposed when a route cannot be verified.</p>
<a class="primary" href="/">Public website</a><a href="/app">Workspace</a></main></body></html>`;

function notFoundResponse() {
  return new NextResponse(notFoundHtml, {
    status: 404,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Robots-Tag": "noindex",
      "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    },
  });
}

export const config = {
  // API responses need the backend-path cache policy as well, including errors.
  matcher: ["/((?!_next/static/|_next/image|brand/|favicon.ico).*)"],
};

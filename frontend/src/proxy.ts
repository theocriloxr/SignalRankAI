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
  const unknownPage = isUnknownPagePath(request.nextUrl.pathname);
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
  // Unknown addresses render the not-found page with a real 404 status.
  const response = unknownPage
    ? NextResponse.rewrite(new URL("/_unknown-page", request.url), { request: { headers: requestHeaders }, status: 404 })
    : NextResponse.next({ request: { headers: requestHeaders } });
  if (unknownPage) response.headers.set("X-Robots-Tag", "noindex");
  response.headers.set("Content-Security-Policy", policy);
  response.headers.set("Cache-Control", "private, no-store, max-age=0");
  return response;
}

export const config = {
  // API responses need the backend-path cache policy as well, including errors.
  matcher: ["/((?!_next/static/|_next/image|brand/|favicon.ico).*)"],
};

import { additionalPublicPages } from "./public-pages.ts";

// Editorial pages defined directly in app/[slug]/page.tsx (the rest live in public-pages).
export const coreEditorialSlugs = ["pricing", "methodology", "risk", "security", "providers", "status", "docs"] as const;

// Single-segment pages served by their own route folder.
const ownRoutes = ["login", "magic-login", "recover", "track-record", "retained-workspace",
  "frontend-health", "frontend_health", "manifest.webmanifest", "app", "api", "brand",
  "sw.js", "retained-session-compat-v1.js", "robots.txt", "sitemap.xml", "favicon.ico", "opengraph-image"];

export const workspaceSections = ["signals", "markets", "research", "watchlists", "alerts", "notifications",
  "paper", "portfolio", "performance", "journal", "analyze", "brokers",
  "billing", "support", "settings", "operations"] as const;

const topLevel = new Set<string>([...ownRoutes, ...coreEditorialSlugs, ...Object.keys(additionalPublicPages)]);
const sections = new Set<string>(workspaceSections);

/**
 * Whether a path can only render the not-found page. Checked before the response
 * starts: once loading.tsx streams the shell, notFound() can no longer change the
 * 200 status, so unknown addresses would look like real pages to crawlers and monitors.
 */
export function isUnknownPagePath(path: string): boolean {
  const parts = path.split("/").filter(Boolean);
  if (parts.length === 0) return false;
  const first = parts[0];
  if (first === ".well-known" || first === "_next") return false;
  if (!topLevel.has(first)) return true;
  if (first === "app" && parts.length > 1) {
    const section = parts[1].toLowerCase();
    if (!sections.has(section)) return true;
    const detail = section === "signals" && parts.length === 3 && parts[2].length <= 64;
    if (parts.length > 2 && !detail) return true;
  }
  if (parts.length > 1 && first !== "app" && first !== "api" && first !== "brand") return true;
  return false;
}

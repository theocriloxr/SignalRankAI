import type { MetadataRoute } from "next";
import { coreEditorialSlugs } from "../lib/known-routes.ts";
import { additionalPublicPages } from "../lib/public-pages.ts";
import { siteOrigin } from "../lib/site-url.ts";

// Legal pages are served by the backend on the same domain (src/lib/server-origin.ts).
const legal = ["terms", "privacy", "cookies", "billing-policy", "risk-disclosure", "accessibility"];

/** Every public page, from the same lists the router uses, so the sitemap cannot drift. */
export default function sitemap(): MetadataRoute.Sitemap {
  const origin = siteOrigin();
  const entry = (path: string, changeFrequency: "daily" | "weekly" | "monthly", priority: number) =>
    ({ url: `${origin}${path}`, changeFrequency, priority });
  const entries = [
    entry("/", "weekly", 1),
    entry("/track-record", "daily", 0.9),
    ...coreEditorialSlugs.map(slug => entry(`/${slug}`, slug === "status" ? "daily" : "monthly",
      slug === "pricing" ? 0.9 : 0.7)),
    ...Object.keys(additionalPublicPages).map(slug => entry(`/${slug}`, "monthly", 0.6)),
    ...legal.map(slug => entry(`/${slug}`, "monthly", 0.3)),
  ];
  // A page can be in two lists (privacy is both editorial and legal): keep its first entry.
  const seen = new Set<string>();
  return entries.filter(e => !seen.has(e.url) && Boolean(seen.add(e.url)));
}

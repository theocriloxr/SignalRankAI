/**
 * The public site's own origin, for absolute canonical links, robots.txt and the sitemap
 * (21 Dec 2026: canonicals were relative, `/robots.txt` and `/sitemap.xml` answered 200 with
 * an HTML page). Operator setting SIGNALRANK_PUBLIC_SITE_URL; HTTPS origin only.
 */
export const DEFAULT_SITE_ORIGIN = "https://www.signalrank.criloxsolutions.com";

export function siteOrigin(raw = process.env.SIGNALRANK_PUBLIC_SITE_URL): string {
  if (!raw?.trim()) return DEFAULT_SITE_ORIGIN;
  try {
    const url = new URL(raw.trim());
    if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash || url.pathname !== "/") {
      return DEFAULT_SITE_ORIGIN;
    }
    return url.origin;
  } catch {
    return DEFAULT_SITE_ORIGIN;
  }
}

import type { MetadataRoute } from "next";
import { siteOrigin } from "../lib/site-url.ts";

/** Public pages may be crawled; accounts, the workspace and the API may not. */
export default function robots(): MetadataRoute.Robots {
  const origin = siteOrigin();
  return {
    rules: {
      userAgent: "*",
      allow: "/",
      disallow: ["/app", "/api/", "/login", "/recover", "/magic-login", "/activate", "/retained-workspace",
        "/billing/", "/webhook", "/webhooks/", "/telegram/", "/paystack/", "/broker/", "/payout/"],
    },
    sitemap: `${origin}/sitemap.xml`,
    host: origin,
  };
}

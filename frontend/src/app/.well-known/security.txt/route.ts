import { siteOrigin } from "../../../lib/site-url.ts";
import { securityTxt } from "../../../lib/security-txt.ts";

export function GET(): Response {
  return new Response(securityTxt(siteOrigin()), {
    headers: { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=86400" },
  });
}

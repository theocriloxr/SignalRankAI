/** RFC 9116 disclosure contact (22 Dec 2026): researchers had nowhere to report issues. */
export function securityTxt(origin: string, now: Date = new Date()): string {
  const expires = new Date(now.getTime() + 180 * 24 * 3600 * 1000);
  expires.setUTCHours(0, 0, 0, 0);
  return [
    "Contact: mailto:hello@criloxsolutions.com",
    `Expires: ${expires.toISOString()}`,
    "Preferred-Languages: en",
    `Canonical: ${origin}/.well-known/security.txt`,
    `Policy: ${origin}/security`,
    "",
  ].join("\n");
}

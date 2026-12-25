import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { ImageResponse } from "next/og";

/** Link preview for every public page (21 Dec 2026: shared links had no image or card). */
export const alt = "SignalRankAI — multi-asset trading signals with their real record";
export const size = { width: 1200, height: 630 };
export const contentType = "image/png";

export default async function OpenGraphImage() {
  // The real SignalRank mark, the same file browsers use as the app icon.
  const mark = await readFile(join(process.cwd(), "public/brand/icon-192.png"));
  const markSrc = `data:image/png;base64,${mark.toString("base64")}`;
  return new ImageResponse(
    (
      <div style={{ width: "100%", height: "100%", display: "flex", flexDirection: "column", justifyContent: "space-between",
        padding: "72px 80px", background: "#161512", color: "#f6f3ec", fontFamily: "sans-serif" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 20, fontSize: 34, letterSpacing: -0.5 }}>
          <img src={markSrc} width={56} height={56} alt="" style={{ borderRadius: 14 }} />
          SignalRankAI
        </div>
        <div style={{ display: "flex", flexDirection: "column", gap: 24 }}>
          <div style={{ fontSize: 70, fontWeight: 700, lineHeight: 1.05, letterSpacing: -2 }}>
            Trading signals with their real record
          </div>
          <div style={{ fontSize: 32, color: "#c9c3b6", lineHeight: 1.3 }}>
            Crypto, FX, stocks, indices and commodities. Every delivered call is tracked to its result, misses included.
          </div>
        </div>
        <div style={{ display: "flex", fontSize: 26, color: "#a39d90" }}>signalrank.criloxsolutions.com</div>
      </div>
    ),
    { ...size },
  );
}

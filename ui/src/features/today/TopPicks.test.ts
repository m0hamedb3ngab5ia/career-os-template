import { describe, expect, it } from "vitest";
import { postedLine } from "./TopPicks";

const base = { posted_at: null, found_at: null } as unknown as Parameters<typeof postedLine>[0];
const NOW = new Date("2026-11-28T12:00:00");

describe("postedLine (freshness first)", () => {
  it("shows when the employer posted it", () => {
    expect(postedLine({ ...base, posted_at: "2026-11-26" }, NOW)).toBe("posted 2 days ago");
  });
  it("falls back to when career-os found it", () => {
    expect(postedLine({ ...base, found_at: "2026-11-27T12:00:00" }, NOW)).toBe("found yesterday");
  });
  it("is null with no dates", () => {
    expect(postedLine(base, NOW)).toBeNull();
  });
});

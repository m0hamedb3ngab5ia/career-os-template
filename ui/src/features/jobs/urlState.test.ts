import { describe, expect, it } from "vitest";
import { DEFAULT_SORT, effectiveView, readView, sortCaption, toggleSort, writeView } from "./urlState";

describe("Jobs URL state", () => {
  it("reads defaults from an empty query string", () => {
    expect(readView(new URLSearchParams())).toEqual({
      tab: "recommended",
      view: "", stage: "", posted: 0,
      q: "",
      location: "",
      sort: DEFAULT_SORT,
      hidden: [],
      selected: [],
      filters: {},
    });
  });

  it("reads and writes column filters: value lists (backslash-escaped commas) and min..max ranges", () => {
    const v = readView(new URLSearchParams("f.status=queued,applied&f.company=Acme%5C%2C%20Inc.&f.fit=80..&f.found_at=..2026-02-01&f.bogus=1&f.tier=&f.qa_score=5"));
    expect(v.filters).toEqual({
      status: { kind: "values", values: ["queued", "applied"] },
      company: { kind: "values", values: ["Acme, Inc."] },
      fit: { kind: "range", min: "80", max: "" },
      found_at: { kind: "range", min: "", max: "2026-02-01" },
    });
    const p = writeView(new URLSearchParams("f.fit=80..&sort=company"), { filters: v.filters });
    expect(p.get("f.status")).toBe("queued,applied");
    expect(p.get("f.company")).toBe("Acme\\, Inc.");
    // Only the literal comma is escaped once (as %5C%2C); it isn't run through encodeURIComponent
    // first and then percent-encoded again by URLSearchParams.
    expect(p.toString()).toContain("f.company=Acme%5C%2C");
    expect(p.get("f.fit")).toBe("80..");
    expect(p.get("f.found_at")).toBe("..2026-02-01");
    expect(p.get("sort")).toBe("company");
    const cleared = writeView(p, { filters: {} });
    expect([...cleared.keys()]).toEqual(["sort"]);
  });

  it("round-trips values with a literal trailing backslash", () => {
    const filters = { company: { kind: "values" as const, values: ["Acme\\", "Globex"] } };
    const p = writeView(new URLSearchParams(), { filters });
    const v = readView(p);
    expect(v.filters).toEqual(filters);
  });

  it("reads tab, q, sort, hidden columns and selection; ignores junk", () => {
    const v = readView(new URLSearchParams("tab=inprogress&view=table&q=data&loc=remote&sort=company&cols=ats,qa,bogus&sel=a1,b2"));
    expect(v).toEqual({
      tab: "inprogress",
      view: "table", stage: "",
      q: "data",
      location: "remote",
      posted: 0,
      sort: "company",
      hidden: ["ats", "qa"],
      selected: ["a1", "b2"],
      filters: {},
    });
    expect(readView(new URLSearchParams("sort=-location")).sort).toBe("-location");
    expect(readView(new URLSearchParams("tab=nope&sort=drop_table")).tab).toBe("recommended");
    expect(readView(new URLSearchParams("tab=saved")).tab).toBe("recommended"); // retired tab, old links still open
    expect(readView(new URLSearchParams("sort=drop_table")).sort).toBe(DEFAULT_SORT);
  });

  it("writes only non-default values, keeping unrelated params", () => {
    const p = writeView(new URLSearchParams("x=1&tab=inprogress"), { tab: "recommended", q: "globex", sort: "-fit" });
    expect(p.toString()).toBe("x=1&q=globex");
    expect(writeView(new URLSearchParams(), { location: " Remote " }).toString()).toBe("loc=Remote");
    expect(writeView(new URLSearchParams(), { hidden: ["ats"], selected: ["a1", "b2"] }).toString()).toBe(
      "cols=ats&sel=a1%2Cb2",
    );
  });

  it("view: URL wins, then the remembered one, then List; Board only on Applied", () => {
    expect(readView(new URLSearchParams("view=grid")).view).toBe("");
    expect(effectiveView("", undefined, "inprogress")).toBe("list");
    expect(effectiveView("", "table", "inprogress")).toBe("table");
    expect(effectiveView("list", "table", "inprogress")).toBe("list");
    expect(effectiveView("board", undefined, "applied")).toBe("board");
    expect(effectiveView("board", undefined, "recommended")).toBe("list");
    expect(writeView(new URLSearchParams(), { view: "table" }).toString()).toBe("view=table");
  });

  it("clicking a header sorts by it in its natural direction, clicking again flips it", () => {
    expect(toggleSort("-fit", "fit")).toBe("fit");
    expect(toggleSort("fit", "fit")).toBe("-fit");
    expect(toggleSort("-fit", "company")).toBe("company");
    expect(toggleSort("-fit", "found_at")).toBe("-found_at");
  });

  it("describes the sort in words for the table caption", () => {
    expect(sortCaption("-fit")).toBe("sorted by fit, highest first");
    expect(sortCaption("company")).toBe("sorted by company, A to Z");
    expect(sortCaption("-location")).toBe("sorted by location, Z to A");
    expect(sortCaption("-applied_at")).toBe("sorted by applied date, newest first");
  });
});

describe("stage param", () => {
  it("reads ?stage= on Applied only and drops it with the tab", () => {
    expect(readView(new URLSearchParams("tab=applied&stage=closed")).stage).toBe("closed");
    expect(readView(new URLSearchParams("tab=inprogress&stage=closed")).stage).toBe("");
    expect(readView(new URLSearchParams("tab=applied&stage=bogus")).stage).toBe("");
    const p = writeView(new URLSearchParams("tab=applied&stage=offer"), { tab: "inprogress" });
    expect(p.has("stage")).toBe(false);
  });

  it("reads and writes posted within; ignores other values; absent = any", () => {
    expect(readView(new URLSearchParams("posted=14")).posted).toBe(14);
    expect(readView(new URLSearchParams("posted=5")).posted).toBe(0);
    expect(readView(new URLSearchParams("tab=inprogress")).tab).toBe("inprogress");
    expect(writeView(new URLSearchParams(), { posted: 7 }).get("posted")).toBe("7");
    expect(writeView(new URLSearchParams("posted=7"), { posted: 0 }).has("posted")).toBe(false);
  });
});

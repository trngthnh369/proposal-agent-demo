import { describe, expect, it } from "vitest";

import { amountError, formatHundredths, lineAmount, previewTotals, toHundredths } from "./money";

describe("money", () => {
  it("should round half-up at two places like the server", () => {
    expect(toHundredths("1.005")).toBe(101n);
    expect(toHundredths("1.004999")).toBe(100n);
    expect(toHundredths("12")).toBe(1200n);
    expect(toHundredths(".5")).toBe(50n);
    expect(toHundredths("1.005e0")).toBeNull();
    expect(toHundredths("abc")).toBeNull();
  });

  it("should round each line amount half-up before summing", () => {
    // 0.33 h x 1.50 USD = 0.495 -> 0.50 per line, as domain/totals.py rounds per line.
    expect(lineAmount(33n, 150n)).toBe(50n);
    expect(previewTotals([
      { hours: "0.33", rate: "1.50" },
      { hours: "0.33", rate: "1.50" },
    ])).toEqual({ hours: "0.66", usd: "1.00" });
    expect(formatHundredths(123456789n)).toBe("1,234,567.89");
  });

  it("should reject amounts the server would refuse", () => {
    expect(amountError("12.5", 5000)).toBeNull();
    expect(amountError("-1", 5000)).toBe("Must not be negative");
    expect(amountError("5001", 5000)).toMatch(/at most/);
    expect(amountError("1_000", 5000)).toMatch(/number/);
    expect(amountError("", 5000)).toMatch(/number/);
  });
});

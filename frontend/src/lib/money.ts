// Client mirror of `domain/money.py` for input checks and a totals preview. The server stays
// authoritative: it re-parses every amount and recomputes the totals (CC3).

// Plain ASCII decimal notation, as `parse_amount` accepts it.
const NUMBER = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;

export const MAX_LINE_HOURS = 5000;
export const MAX_RATE_USD = 1000;

/** An error message for an hours or rate field, or null when the server would accept it. */
export function amountError(text: string, maximum: number): string | null {
  const value = text.trim();
  if (!NUMBER.test(value)) {
    return "Enter a number, for example 12.5";
  }
  const number = Number(value);
  if (!Number.isFinite(number)) {
    return "Enter a finite number";
  }
  if (number < 0) {
    return "Must not be negative";
  }
  if (number > maximum) {
    return `Must be at most ${maximum.toLocaleString("en-US")}`;
  }
  return null;
}

/** The amount in hundredths, rounded half-up like the server (`round_2dp`). */
export function toHundredths(text: string): bigint | null {
  const value = text.trim();
  if (!NUMBER.test(value)) {
    return null;
  }
  if (/[eE]/.test(value)) {
    // Exponent notation is valid input, but a float would round it differently from the
    // server's Decimal: no preview rather than a wrong one.
    return null;
  }
  const negative = value.startsWith("-");
  const unsigned = value.replace(/^[+-]/, "");
  const [whole = "", fraction = ""] = unsigned.split(".");
  const padded = (fraction + "000").slice(0, 3);
  // Half-up at two places depends on the third decimal only: later digits cannot move a
  // value across the half.
  const thousandths = BigInt(whole || "0") * 1000n + BigInt(padded);
  let hundredths = thousandths / 10n;
  if (thousandths % 10n >= 5n) {
    hundredths += 1n;
  }
  return negative ? -hundredths : hundredths;
}

/** Hours times rate (both in hundredths), as USD hundredths rounded half-up. */
export function lineAmount(hours: bigint, rate: bigint): bigint {
  const product = hours * rate; // in ten-thousandths
  const quotient = product / 100n;
  return product % 100n >= 50n ? quotient + 1n : quotient;
}

export function formatHundredths(value: bigint): string {
  const negative = value < 0n;
  const abs = negative ? -value : value;
  const whole = (abs / 100n).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  const cents = (abs % 100n).toString().padStart(2, "0");
  return `${negative ? "-" : ""}${whole}.${cents}`;
}

/** Format a decimal string from the API (for example "1234.5") with two places. */
export function formatAmount(text: string): string {
  const hundredths = toHundredths(text);
  return hundredths === null ? text : formatHundredths(hundredths);
}

export function previewTotals(
  lines: { hours: string; rate: string }[],
): { hours: string; usd: string } | null {
  let hours = 0n;
  let usd = 0n;
  for (const line of lines) {
    const h = toHundredths(line.hours);
    const r = toHundredths(line.rate);
    if (h === null || r === null) {
      return null;
    }
    hours += h;
    usd += lineAmount(h, r);
  }
  return { hours: formatHundredths(hours), usd: formatHundredths(usd) };
}

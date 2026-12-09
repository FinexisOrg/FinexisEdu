import type { FeeTier, FxRates, LaterYearFee, Programme, Tier } from "./schema";

export type Residency = "citizen" | "pr" | "international";

export interface CalcInput {
  programme: Programme;
  currency: string;
  residency: Residency;
  startYear: number;
  /** Yearly fee increase as a fraction, e.g. 0.03 for 3%. */
  feeIncrease: number;
  durationYears?: number;
  /**
   * Singapore universities: charge exactly the student's tier and never fall
   * back to the international rate. Years without that tier count as missing.
   */
  strictTier?: boolean;
  /** Year whose prices `tuitionAtBaseYear` is expressed in; defaults to `PRICE_BASE_YEAR`. */
  priceBaseYear?: number;
}

export interface YearBreakdown {
  /** Calendar year the academic year starts in. */
  academicYear: number;
  /** Share of a full year charged, below 1 only for a final partial year. */
  fraction: number;
  /** "history": an earlier year's published fee; "current": the latest published fee; "projected": grown from it. */
  basis: "history" | "current" | "projected";
  /** True when this year of study has its own published fee (see `Programme.laterYears`). */
  laterYear: boolean;
  tuition: number;
  /**
   * The same year's tuition at base-year prices (this year's, see
   * `CalcInput.priceBaseYear`): `tuition` with the fee rises since then
   * (published or projected) taken out. Never above `tuition`.
   */
  tuitionAtBaseYear: number;
  compulsoryFees: number;
  oneOffFees: number;
  total: number;
}

export interface CalcResult {
  tier: Tier;
  durationYears: number;
  /** True when any year uses a projected (not yet published) fee. */
  projected: boolean;
  /** True when an earlier year's tuition was published without its other fees, so current ones were used. */
  otherFeesFromCurrent: boolean;
  /** True when later years of study are priced from their own published fee rather than the first year's. */
  laterYearFees: boolean;
  /** True when a later-year fee was derived from a programme total rather than quoted per year. */
  laterYearsEstimated: boolean;
  /**
   * Fee years needed but not on file: the start year for cohort-locked
   * programmes, else each missing academic year. When non-empty, `years` and `totalLocal` are incomplete and must
   * not be shown as a total.
   */
  missingYears: number[];
  years: YearBreakdown[];
  totalLocal: number;
}

/**
 * Picks the fee tier for a student. Citizen and PR rates only exist at
 * Singapore universities; everywhere else a Singaporean pays the
 * international rate.
 */
export function pickTier(programme: Programme, residency: Residency): { tier: Tier; fees: FeeTier } {
  const fees = programme.fees[residency];
  if (fees) return { tier: residency, fees };
  return { tier: "international", fees: programme.fees.international };
}

/**
 * Whether the data has the right rate for this student. Singapore universities
 * charge Citizens and PRs subsidised rates, so the international rate must not
 * stand in for a missing one there.
 */
export function hasRateFor(country: string, programme: Programme, residency: Residency): boolean {
  return country !== "sg" || residency === "international" || programme.fees[residency] !== undefined;
}

/** The year the Inflation comparison prices tuition at. */
/** Earliest base year for "at today's prices"; the site passes the current year. */
export const PRICE_BASE_YEAR = 2026;

export interface YearFees {
  fees: FeeTier;
  /** Years after the latest published fee year; above 0 means the fee must be projected. */
  yearsAhead: number;
  fromHistory: boolean;
  otherFeesFromCurrent: boolean;
  /** A history entry's own later-year fees, when it has them. */
  laterYears?: LaterYearFee[];
}

/**
 * The fee for `year`: the current published fee (years ahead of it are
 * projected by the caller), or for earlier years the published history entry.
 * Returns null when an earlier year has no published figure; the calculator
 * never estimates the past.
 */
export function feesForYear(programme: Programme, tier: Tier, year: number): YearFees | null {
  const current = programme.fees[tier];
  if (year >= programme.feeYear) {
    if (!current) return null;
    return { fees: current, yearsAhead: year - programme.feeYear, fromHistory: false, otherFeesFromCurrent: false };
  }
  const h = programme.feeHistory.find((e) => e.feeYear === year && e.tier === tier);
  if (!h) return null;
  const fallback = current ?? programme.fees.international;
  const otherFeesFromCurrent =
    (h.annualCompulsoryFees === undefined && fallback.annualCompulsoryFees > 0) ||
    (h.oneOffFees === undefined && fallback.oneOffFees > 0);
  return {
    fees: {
      annualTuition: h.annualTuition,
      annualCompulsoryFees: h.annualCompulsoryFees ?? fallback.annualCompulsoryFees,
      oneOffFees: h.oneOffFees ?? fallback.oneOffFees,
    },
    yearsAhead: 0,
    fromHistory: true,
    otherFeesFromCurrent,
    laterYears: h.laterYears,
  };
}

/** The fee published for `yearOfStudy` (1-based) when it differs from the first year's, or undefined. */
export function laterYearFee(
  programme: Programme,
  tier: Tier,
  yearOfStudy: number,
  laterYears: LaterYearFee[] = programme.laterYears,
): LaterYearFee | undefined {
  // The latest applicable year wins; at the same year an entry for this tier
  // beats one that applies to every tier.
  return laterYears
    .filter((l) => l.fromYear <= yearOfStudy && (!l.tier || l.tier === tier))
    .sort(
      (a, b) =>
        b.fromYear - a.fromYear || Number(b.tier === tier) - Number(a.tier === tier),
    )[0];
}

/**
 * Total university fees for a programme, in the university's own currency.
 *
 * Cohort-locked programmes charge the start year's fee for the whole degree;
 * others charge each academic year's fee. Years up to the latest published fee
 * year use published figures (current or `feeHistory`); later years grow the
 * latest fee by `feeIncrease` per year. Years of study with their own published
 * fee (`laterYears`, e.g. clinical years of medicine) use that fee instead of
 * the first year's, grown the same way.
 */
export function calculate(input: CalcInput): CalcResult {
  const { programme, residency, startYear, feeIncrease } = input;
  const durationYears = input.durationYears ?? programme.durationYears;
  const tier = input.strictTier ? residency : pickTier(programme, residency).tier;

  const years: YearBreakdown[] = [];
  const missingYears: number[] = [];
  let projected = false;
  let otherFeesFromCurrent = false;
  let laterYearFees = false;
  let laterYearsEstimated = false;
  const base = baseYearTuition(programme, tier, feeIncrease, input.priceBaseYear);
  for (let y = 0; y < Math.ceil(durationYears); y++) {
    const academicYear = startYear + y;
    const pricedYear = programme.cohortLocked ? startYear : academicYear;
    const yf = feesForYear(programme, tier, pricedYear);
    if (!yf) {
      if (!missingYears.includes(pricedYear)) missingYears.push(pricedYear);
      continue;
    }
    const growth = Math.pow(1 + feeIncrease, yf.yearsAhead);
    if (yf.yearsAhead > 0) projected = true;
    if (yf.otherFeesFromCurrent && (yf.fees.annualCompulsoryFees > 0 || (y === 0 && yf.fees.oneOffFees > 0))) {
      otherFeesFromCurrent = true;
    }

    const later = laterYearFee(programme, tier, y + 1, yf.laterYears);
    if (later) {
      laterYearFees = true;
      if (later.estimate) laterYearsEstimated = true;
    }
    const fraction = Math.min(1, durationYears - y);
    const tuition = (later?.annualTuition ?? yf.fees.annualTuition) * fraction * growth;
    // Scale by how the first-year fee moved between the base year and the priced year,
    // so a later year's own fee (e.g. clinical years) keeps its premium.
    const priced = yf.fees.annualTuition * growth;
    const tuitionAtBaseYear =
      priced > 0 && base !== undefined ? Math.min(tuition, (tuition * base) / priced) : tuition;
    const compulsoryFees =
      (later?.annualCompulsoryFees ?? yf.fees.annualCompulsoryFees) * fraction * growth;
    const oneOffFees = y === 0 ? yf.fees.oneOffFees * growth : 0;
    years.push({
      academicYear,
      fraction,
      basis: yf.fromHistory ? "history" : yf.yearsAhead > 0 ? "projected" : "current",
      laterYear: later !== undefined,
      tuition,
      tuitionAtBaseYear,
      compulsoryFees,
      oneOffFees,
      total: tuition + compulsoryFees + oneOffFees,
    });
  }

  return {
    tier,
    durationYears,
    projected,
    otherFeesFromCurrent,
    laterYearFees,
    laterYearsEstimated,
    missingYears,
    years,
    totalLocal: years.reduce((sum, y) => sum + y.total, 0),
  };
}

/**
 * The first-year tuition for `baseYear` (default `PRICE_BASE_YEAR`): published for that year, else
 * the nearest published fee moved by `feeIncrease` a year (forward from an
 * older fee, backward from a newer one). Undefined when there is none.
 */
export function baseYearTuition(
  programme: Programme,
  tier: Tier,
  feeIncrease: number,
  baseYear: number = PRICE_BASE_YEAR,
): number | undefined {
  const yf = feesForYear(programme, tier, baseYear);
  if (yf) return yf.fees.annualTuition * Math.pow(1 + feeIncrease, yf.yearsAhead);
  const current = programme.fees[tier];
  if (!current) return undefined;
  return current.annualTuition / Math.pow(1 + feeIncrease, programme.feeYear - baseYear);
}

/** Converts an amount in `currency` to SGD. Rates are units of currency per 1 SGD. */
export function toSgd(amount: number, currency: string, fx: FxRates): number {
  if (currency === "SGD") return amount;
  const rate = fx.rates[currency];
  if (!rate) throw new Error(`No exchange rate for ${currency}`);
  return amount / rate;
}

/** True when a fee entry has not been checked for more than `maxAgeDays`. */
export function isStale(lastVerified: string, today: Date, maxAgeDays = 365): boolean {
  const ageMs = today.getTime() - new Date(lastVerified).getTime();
  return ageMs > maxAgeDays * 24 * 60 * 60 * 1000;
}

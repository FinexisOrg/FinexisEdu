"""Refreshes data/ from university fee pages and exchange rates (ECB, then Frankfurter or the IMF).

    python -m scrapers.run               # update data/ and write scrapers/out/summary.md
    python -m scrapers.run --dry-run     # print what would change, write nothing
    python -m scrapers.run --only nus    # just one university

The monthly GitHub Action runs this, then scrapers/guard.py checks the result. Changes that pass
every check go straight to main (and so to the live site); anything else waits as a pull request.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import requests
import yaml
from pydantic import HttpUrl

from .fetch import fetch_text
from .models import FeeHistoryEntry, Programme, Registry, Source, University

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
REGISTRY_PATH = Path(__file__).resolve().parent / "registry.yaml"
# Extra registry files, one per university or country, merged with registry.yaml.
REGISTRY_DIR = Path(__file__).resolve().parent / "registry.d"
SUMMARY_PATH = Path(__file__).resolve().parent / "out" / "summary.md"

FLAG_THRESHOLD = 0.25  # changes bigger than this are called out for review
MANUAL_CHECK_AFTER = timedelta(days=330)
# The currencies the site started with, in their original order; others follow A to Z.
FIRST_CURRENCIES = ["GBP", "AUD", "USD", "EUR", "CAD", "NZD", "CHF", "JPY"]


def fx_currencies(data_dir: Path) -> list[str]:
    """Every country's currency except SGD (mirrors fxCurrencies in lib/fx.ts)."""
    used = {json.loads(f.read_text())["currency"] for f in (data_dir / "countries").glob("*.json")} - {"SGD"}
    return [c for c in FIRST_CURRENCIES if c in used] + sorted(used - set(FIRST_CURRENCIES))

Fetcher = Callable[[str, str], str]


def load_registry(path: Path = REGISTRY_PATH, extra_dir: Path = REGISTRY_DIR) -> Registry:
    """registry.yaml plus every `sources:` list in registry.d/*.yaml, in filename order."""
    sources = list(yaml.safe_load(path.read_text())["sources"])
    if extra_dir.is_dir():
        for part in sorted(extra_dir.glob("*.yaml")):
            sources.extend(yaml.safe_load(part.read_text()).get("sources") or [])
    return Registry.model_validate({"sources": sources})


@dataclass
class Change:
    university: str
    programme: str
    what: str
    old: float | None
    new: float

    @property
    def pct(self) -> float | None:
        return None if not self.old else (self.new - self.old) / self.old

    @property
    def flagged(self) -> bool:
        return self.pct is None or abs(self.pct) > FLAG_THRESHOLD


@dataclass
class Report:
    changes: list[Change] = field(default_factory=list)
    verified: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


# "358,34" (a decimal comma, as on German pages) as opposed to "28,140" (a thousands comma).
_DECIMAL_COMMA = re.compile(r"^\d{1,3}(?:[.\u2019' ]\d{3})*,\d{2}$")


def _number(group: str) -> float | None:
    group = group.strip()
    if _DECIMAL_COMMA.match(group):
        group = re.sub(r"[^\d,]", "", group).replace(",", ".")
    digits = re.sub(r"[^\d.]", "", group)
    try:
        return float(digits)
    except ValueError:
        return None


def extract_figure(text: str, pattern: str) -> tuple[float, int | None] | None:
    """The amount matched by `pattern`, and the year its named `year` group gives (or None).
    With several unnamed capture groups the amounts are added up, for fees published as
    separate line items."""
    m = re.search(pattern, text, re.IGNORECASE)
    if not m:
        return None
    named = set(m.re.groupindex.values())
    total = 0.0
    for i, group in enumerate(m.groups(), start=1):
        if i in named:
            continue
        value = _number(group or "")
        if value is None:
            return None
        total += value
    year = m.groupdict().get("year")
    return total, (int(year) if year and year.isdigit() else None)


def extract_amount(text: str, pattern: str) -> float | None:
    figure = extract_figure(text, pattern)
    return None if figure is None else figure[0]


def extract_year(text: str, pattern: str) -> int | None:
    years = [int(y) for y in re.findall(pattern, text, re.IGNORECASE) if str(y).isdigit()]
    return max(years) if years else None


def matching_programmes(uni: University, level, field_, name) -> list[Programme]:
    return [
        p
        for p in uni.programmes
        if (level is None or p.level == level)
        and (field_ is None or p.field == field_)
        and (name is None or name.lower() in p.name.lower())
    ]


def manual_only_urls(registry: Registry) -> dict[str, set[str]]:
    """Per university, the pages listed only as `manual: true`. A programme citing one of them
    had its fee entered by hand, so scraped pages leave it alone."""
    manual: dict[str, set[str]] = {}
    scraped: dict[str, set[str]] = {}
    for s in registry.sources:
        (manual if s.manual else scraped).setdefault(s.university, set()).add(str(s.url))
    return {u: urls - scraped.get(u, set()) for u, urls in manual.items()}


def reachable(source: Source, target, programme: Programme, hand_entered: set[str]) -> bool:
    """Whether `target` on `source` may change `programme`.

    - A partner's programme (such as NIE's under NTU, or a SIM partner's) is only changed by a
      target that names it, since the host university's field-wide rules don't apply to it.
    - A programme citing a manual page is only changed by a source that lists that page in
      `also_covers` (the same table under another address).
    - Tuition only ever comes from the page the programme cites (or one in `also_covers`), so a
      field-wide rule on one programme's page can't set another programme's tuition. Compulsory
      and one-off fees may come from a separate page, such as a university-wide services fee."""
    if programme.partner and not target.programme:
        return False
    url = str(programme.sourceUrl)
    covered = url == str(source.url) or url in {str(u) for u in source.also_covers}
    if target.key == "annualTuition" and not covered:
        return False
    return url not in hand_entered or covered


def target_programmes(source: Source, target, uni: University, hand_entered: set[str]) -> list[Programme]:
    return [
        p
        for p in matching_programmes(uni, target.level, target.field, target.programme)
        if reachable(source, target, p, hand_entered)
        and not any(x.lower() in p.name.lower() for x in target.exclude)
    ]


def apply_source(
    source: Source, text: str, uni: University, today: date, report: Report, hand_entered: set[str] | None = None
) -> None:
    """Updates `uni` in place from one source page's text."""
    hand_entered = hand_entered or set()
    # (programme, tier, key, amount, year the figure is for or None)
    found: list[tuple[Programme, str, str, float, int | None]] = []
    for t in source.targets:
        figure = extract_figure(text, t.pattern)
        label = f"{uni.id} {t.level or '*'}/{t.field or '*'} {t.tier} {t.key}"
        if figure is None:
            report.problems.append(f"{label}: pattern not found on {source.url}")
            continue
        amount = round(figure[0] * t.multiplier - t.subtract, 2)
        if amount < 0:
            report.problems.append(f"{label}: figure on {source.url} is smaller than the amount to subtract")
            continue
        if t.key.startswith("living."):
            apply_living(uni, t.key.removeprefix("living."), amount, today, report)
            continue
        progs = target_programmes(source, t, uni, hand_entered)
        if not progs:
            if not matching_programmes(uni, t.level, t.field, t.programme):
                report.problems.append(f"{label}: no programme in data/ matches this target")
            continue
        for p in progs:
            found.append((p, t.tier, t.key, amount, figure[1]))

    page_year = extract_year(text, source.year_pattern) if source.year_pattern else None
    touched = {id(p): p for p, *_ in found}
    # The year each programme's tuition on this page is for: its own row's year where the
    # pattern gives one, else the page's.
    row_years: dict[int, set[int]] = {}
    for p, _tier, key, _amount, year in found:
        if key == "annualTuition" and year:
            row_years.setdefault(id(p), set()).add(year)
    new_year: dict[int, int | None] = {}
    for pid, p in touched.items():
        years = row_years.get(pid)
        if years and len(years) > 1:
            report.problems.append(f"{uni.id} {p.name}: tiers on {source.url} give different years {sorted(years)}; skipped")
            new_year[pid] = -1
        else:
            new_year[pid] = next(iter(years)) if years else page_year

    for pid, p in touched.items():
        year = new_year[pid]
        if year == -1:
            continue
        if year and year < p.feeYear:
            report.problems.append(
                f"{uni.id} {p.name}: page shows {year} fees but data already has {p.feeYear}; skipped"
            )
            continue
        if year and year > p.feeYear:
            # New academic year: keep last year's figures as history before overwriting.
            history = list(p.feeHistory)
            for tier in ("citizen", "pr", "international"):
                fees = getattr(p.fees, tier)
                if fees is not None:
                    entry = FeeHistoryEntry(
                        feeYear=p.feeYear,
                        tier=tier,
                        annualTuition=fees.annualTuition,
                        annualCompulsoryFees=fees.annualCompulsoryFees,
                        oneOffFees=fees.oneOffFees,
                        sourceUrl=p.sourceUrl,
                    )
                    # Last year's later-year fees stay with last year's intake.
                    if later := getattr(p, "laterYears", None):
                        entry.laterYears = later
                    history.append(entry)
            p.feeHistory = history
            report.notes.append(f"{uni.id} {p.name}: fee year {p.feeYear} -> {year}")
            p.feeYear = year

    verified: set[int] = set()
    for p, tier, key, amount, year in found:
        year_now = new_year[id(p)]
        if year_now == -1 or (year_now and year_now < p.feeYear):
            continue
        # A compulsory or one-off fee for a stated year only belongs to programmes priced for it.
        if key != "annualTuition" and year and year != p.feeYear:
            continue
        fees = getattr(p.fees, tier)
        if fees is None:
            report.problems.append(f"{uni.id} {p.name}: no {tier} tier in data to update")
            continue
        old = getattr(fees, key)
        if abs(old - amount) > 0.5:
            report.changes.append(Change(uni.id, p.name, f"{tier} {key}", old, amount))
            setattr(fees, key, amount)
        p.lastVerified = today
        verified.add(id(p))

    for pid, p in touched.items():
        if pid in verified:
            report.verified.append(f"{uni.id}: {p.name}")


def apply_living(uni: University, category: str, monthly: float, today: date, report: Report) -> None:
    living = uni.livingCosts
    if living is None:
        report.problems.append(f"{uni.id}: living-cost target but no livingCosts in data")
        return
    old = getattr(living.monthly, category)
    if abs(old - monthly) > 0.5:
        report.changes.append(Change(uni.id, "living costs", f"monthly {category}", old, monthly))
        setattr(living.monthly, category, monthly)
    if living.lastVerified != today:
        living.lastVerified = today
        report.verified.append(f"{uni.id}: living costs")


# ---------------------------------------------------------------------------
# Data files
# ---------------------------------------------------------------------------


def _tidy(value):
    """Writes 8250.0 as 8250 so diffs stay readable."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _tidy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_tidy(v) for v in value]
    return value


def load_universities(data_dir: Path) -> dict[str, tuple[Path, University]]:
    out = {}
    for path in sorted((data_dir / "universities").glob("*/*.json")):
        uni = University.model_validate_json(path.read_text())
        out[uni.id] = (path, uni)
    return out


def _same_url(a: str, b: str) -> bool:
    try:
        return str(HttpUrl(a)) == str(HttpUrl(b))
    except ValueError:
        return False


def _keep_layout(old, new):
    """`new` with the key order, number style and link spelling of `old` wherever the value is the
    same, so a saved file only differs where a fee actually changed."""
    if isinstance(old, dict) and isinstance(new, dict):
        out = {k: _keep_layout(v, new[k]) if k in new else v for k, v in old.items()}
        out.update({k: v for k, v in new.items() if k not in old})
        return out
    if isinstance(old, list) and isinstance(new, list):
        return [_keep_layout(o, n) for o, n in zip(old, new)] + new[len(old) :]
    if isinstance(old, str) and isinstance(new, str) and old != new and _same_url(old, new):
        return old
    if isinstance(old, (int, float)) and isinstance(new, (int, float)) and old == new:
        return old
    return new


def _inline_containers(text: str) -> dict[tuple, bool]:
    """For each object or array in a JSON text, by path, whether it was written on one line."""
    styles: dict[tuple, bool] = {}
    decoder = json.JSONDecoder()
    i = 0

    def skip(i):
        while text[i] in " \t\r\n":
            i += 1
        return i

    def value(i, path):
        i = skip(i)
        c = text[i]
        if c in "{[":
            start = i
            close = "}" if c == "{" else "]"
            i = skip(i + 1)
            n = 0
            if text[i] != close:
                while True:
                    if c == "{":
                        key, i = decoder.raw_decode(text, i)
                        i = skip(i)
                        assert text[i] == ":"
                        i = value(i + 1, path + (key,))
                    else:
                        i = value(i, path + (n,))
                    n += 1
                    i = skip(i)
                    if text[i] == ",":
                        i = skip(i + 1)
                        continue
                    break
            assert text[i] == close
            styles[path] = "\n" not in text[start:i]
            return i + 1
        _, end = decoder.raw_decode(text, i)
        return end

    value(0, ())
    return styles


def _dumps(v, styles: dict[tuple, bool], path=(), indent=0, inline=False) -> str:
    if not isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    if not v:
        return "{}" if isinstance(v, dict) else "[]"
    if not inline:
        inline = styles.get(path)
        if inline is None and path and isinstance(path[-1], int):
            inline = styles.get(path[:-1] + (0,), False)  # a new list item looks like the first one
    items = v.items() if isinstance(v, dict) else enumerate(v)
    parts = [
        (json.dumps(k, ensure_ascii=False) + ": " if isinstance(v, dict) else "")
        + _dumps(x, styles, path + (k,), indent + 1, bool(inline))
        for k, x in items
    ]
    if inline:
        return "{ " + ", ".join(parts) + " }" if isinstance(v, dict) else "[" + ", ".join(parts) + "]"
    pad = "  " * (indent + 1)
    open_, close = ("{", "}") if isinstance(v, dict) else ("[", "]")
    return open_ + "\n" + ",\n".join(pad + p for p in parts) + "\n" + "  " * indent + close


def save_university(path: Path, uni: University) -> None:
    data = _tidy(uni.model_dump(mode="json", exclude_none=True, exclude_unset=True))
    styles: dict[tuple, bool] = {}
    if path.exists():
        text = path.read_text()
        data = _keep_layout(json.loads(text), data)
        # Objects and lists written on one line (as the editor writes fees) stay on one line, so
        # the saved file only differs where a value changed.
        styles = _inline_containers(text)
    path.write_text(_dumps(data, styles) + "\n")


FX_CODES = json.loads((ROOT / "lib" / "fx-imf.json").read_text())
FX_MAX_AGE_MONTHS = 12  # older IMF rates are treated as missing
FX_MAX_AGE_DAYS = 7  # older central-bank rates from Frankfurter are treated as missing
FX_MAX_GAP = 0.02  # two central banks further apart than this are treated as unreliable
FX_MAJOR_BANKS = ["MAS", "BOE", "BOC", "RBA", "IMF"]
FRANKFURTER = "https://api.frankfurter.dev"


def imf_country(currency: str) -> str | None:
    """The IMF country code whose exchange rate stands for a currency (mirrors imfCountry in lib/fx.ts)."""
    return FX_CODES["area"].get(currency) or FX_CODES["iso3"].get(currency[:2])


def imf_rates(currencies: list[str], today: date) -> tuple[dict[str, float], dict[str, str]]:
    """Units of each currency per SGD from the latest IMF month-end rates, and the month each comes from
    (mirrors getImfRates in lib/fx.ts)."""
    want = {imf_country(c): c for c in currencies if imf_country(c)}
    months_back = today.year * 12 + today.month - 1 - FX_MAX_AGE_MONTHS
    start = f"{months_back // 12}-{months_back % 12 + 1:02d}"
    res = requests.get(
        f"https://api.imf.org/external/sdmx/2.1/data/IMF.STA,ER/{'+'.join(['SGP', *want])}.XDC_USD.EOP_RT.M",
        params={"startPeriod": start},
        headers={"Accept": "application/vnd.sdmx.data+csv;version=1.0.0"},
        timeout=60,
    )
    res.raise_for_status()
    header, *rows = [r.split(",") for r in res.text.strip().splitlines()]
    country, period, value = (header.index(h) for h in ("COUNTRY", "TIME_PERIOD", "OBS_VALUE"))
    series: dict[str, dict[str, float]] = {}
    for r in rows:
        if r[value] and float(r[value]) > 0:
            series.setdefault(r[country], {})[r[period].replace("-M", "-")] = float(r[value])
    sgd = series.get("SGP") or {}
    if not sgd:
        raise ValueError("no IMF rate for the Singapore dollar")
    rates: dict[str, float] = {}
    months: dict[str, str] = {}
    for code, currency in want.items():
        shared = sorted(m for m in series.get(code, {}) if m in sgd)
        if shared:
            rates[currency] = float(f"{series[code][shared[-1]] / sgd[shared[-1]]:.5g}")
            months[currency] = shared[-1]
    return rates, months


def ecb_rates() -> tuple[str, dict[str, float]]:
    """The ECB's daily rates as units per SGD and their date, from the ECB's own file or else
    Frankfurter's copy (mirrors getEcbRates in lib/fx.ts)."""
    try:
        res = requests.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", timeout=30)
        res.raise_for_status()
        day = re.search(r"time=['\"](\d{4}-\d{2}-\d{2})['\"]", res.text)
        per_euro = {"EUR": 1.0} | {
            c: float(r) for c, r in re.findall(r"currency=['\"]([A-Z]{3})['\"]\s+rate=['\"]([\d.]+)['\"]", res.text)
        }
        if not day or "SGD" not in per_euro:
            raise ValueError("no date or SGD rate in the ECB file")
        sgd = per_euro.pop("SGD")
        return day.group(1), {c: float(f"{r / sgd:.5g}") for c, r in per_euro.items()}
    except Exception:  # noqa: BLE001 - fall back to Frankfurter's copy
        res = requests.get(f"{FRANKFURTER}/v1/latest?base=SGD", timeout=30)
        res.raise_for_status()
        body = res.json()
        return body["date"], body["rates"]


def frankfurter_rates(currencies: list[str], today: date) -> tuple[dict[str, float], dict[str, dict[str, str]]]:
    """Units of each currency per SGD from a named central bank through Frankfurter, and the bank and
    date each comes from (mirrors getFrankfurterRates in lib/fx.ts)."""
    res = requests.get(
        f"{FRANKFURTER}/v2/rates", params={"base": "SGD", "quotes": ",".join(currencies), "expand": "providers"}, timeout=60
    )
    res.raise_for_status()
    providers = requests.get(f"{FRANKFURTER}/v2/providers", timeout=60)
    providers.raise_for_status()
    banks = providers.json()
    names = {p["key"]: p["name"] for p in banks}
    oldest = (today - timedelta(days=FX_MAX_AGE_DAYS)).isoformat()
    rates: dict[str, float] = {}
    sources: dict[str, dict[str, str]] = {}
    for row in res.json():
        if row["quote"] not in currencies:
            continue
        order = FX_MAJOR_BANKS + [p["key"] for p in banks if p["pivot_currency"] == row["quote"]]
        fresh = [
            p for key in order for p in row.get("providers") or [] if p["key"] == key and p["date"] >= oldest and p["rate"] > 0
        ]
        if not fresh or (len(fresh) > 1 and abs(fresh[0]["rate"] / fresh[1]["rate"] - 1) > FX_MAX_GAP):
            continue
        rates[row["quote"]] = float(f"{fresh[0]['rate']:.5g}")
        sources[row["quote"]] = {"name": names.get(fresh[0]["key"], fresh[0]["key"]), "date": fresh[0]["date"]}
    return rates, sources


def refresh_fx(data_dir: Path, report: Report, dry_run: bool, today: date | None = None) -> None:
    """ECB rates where published, and for the rest the source chosen in data/settings.json: a central bank
    through Frankfurter or the IMF's month-end rate (mirrors getRates in lib/fx.ts)."""
    other = json.loads((data_dir / "settings.json").read_text()).get("otherExchangeRates", "frankfurter")
    try:
        currencies = fx_currencies(data_dir)
        day, ecb = ecb_rates()
        rates = {c: ecb[c] for c in currencies if c in ecb}
        month_end: dict[str, str] = {}
        sources: dict[str, dict[str, str]] = {}
        if missing := [c for c in currencies if c not in rates]:
            if other == "imf":
                extra, month_end = imf_rates(missing, today or date.today())
            else:
                extra, sources = frankfurter_rates(missing, today or date.today())
            rates |= extra
        if missing := [c for c in currencies if c not in rates]:
            name = "the IMF" if other == "imf" else "a central bank through Frankfurter"
            raise ValueError(f"neither the ECB nor {name} has a recent rate for " + ", ".join(missing))
    except Exception as err:  # noqa: BLE001 - any failure just keeps the old file
        report.problems.append(f"exchange rates: {err}")
        return
    if not dry_run:
        payload: dict = {"base": "SGD", "date": day, "rates": dict(sorted(rates.items()))}
        if month_end:
            payload["monthEnd"] = dict(sorted(month_end.items()))
        if sources:
            payload["sources"] = dict(sorted(sources.items()))
        (data_dir / "fx-fallback.json").write_text(json.dumps(payload, indent=2) + "\n")
    report.notes.append(f"fallback exchange rates refreshed ({day})")


def _median_rate(growth: list[float]) -> float:
    return round(min(max(statistics.median(growth), 0.0), 0.15), 3)


def update_fee_increase_defaults(data_dir: Path, unis: list[University], report: Report, dry_run: bool) -> None:
    """Sets each country's default yearly increase to the median observed increase,
    once there are at least five fee series with two or more years of history.

    Each series contributes one observation: its compound yearly growth from
    the earliest to the latest published fee. Taking every year-on-year step
    instead would bias the median towards zero where fees rise in steps every
    other year, as Singapore Citizen fees do. Rates are also kept per fee tier,
    since Singapore Citizen fees rise far more slowly than international ones.
    Identical fee series within a university (e.g. one national rate listed
    under ten faculties) count once.
    """
    for path in sorted((data_dir / "countries").glob("*.json")):
        country = json.loads(path.read_text())
        by_tier: dict[str, list[float]] = {"citizen": [], "pr": [], "international": []}
        for uni in (u for u in unis if u.country == country["code"]):
            seen: set[tuple] = set()
            for p in uni.programmes:
                for tier, growth in by_tier.items():
                    current = getattr(p.fees, tier)
                    history = [(h.feeYear, h.annualTuition) for h in p.feeHistory if h.tier == tier]
                    series = tuple(sorted(history + ([(p.feeYear, current.annualTuition)] if current else [])))
                    if len(series) < 2 or (tier, series) in seen:
                        continue
                    seen.add((tier, series))
                    (y0, a), (y1, b) = series[0], series[-1]
                    if y1 > y0 and a > 0:
                        growth.append((b / a) ** (1 / (y1 - y0)) - 1)

        updated = dict(country)
        all_growth = [g for gs in by_tier.values() for g in gs]
        if len(all_growth) >= 5:
            updated["defaultFeeIncrease"] = _median_rate(all_growth)
        tiers = {t: _median_rate(gs) for t, gs in by_tier.items() if len(gs) >= 5}
        if len(tiers) > 1:
            updated["feeIncreaseByTier"] = tiers
        if updated != country:
            report.notes.append(
                f"{country['name']}: fee history now suggests a default yearly increase of "
                f"{updated['defaultFeeIncrease']:.1%} (currently {country['defaultFeeIncrease']:.1%}; change it in the "
                "editor if it should follow)"
                + (f"; by tier {', '.join(f'{t} {r:.1%}' for t, r in tiers.items())}" if len(tiers) > 1 else "")
                + f" ({len(all_growth)} observations)"
            )
            if not dry_run:
                path.write_text(json.dumps(updated, indent=2) + "\n")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def run(
    registry: Registry,
    data_dir: Path,
    today: date,
    fetch: Fetcher = fetch_text,
    dry_run: bool = False,
    only: str | None = None,
    with_fx: bool = True,
) -> Report:
    report = Report()
    unis = load_universities(data_dir)
    dirty: set[str] = set()
    pages: dict[str, str] = {}
    hand_entered = manual_only_urls(registry)

    # Pages that set tuition first, so a compulsory fee given for a stated year (which only goes to
    # programmes priced for that year) sees each programme's fee year after this run's moves.
    sources = sorted(registry.sources, key=lambda s: not any(t.key == "annualTuition" for t in s.targets))
    for source in sources:
        if only and source.university != only:
            continue
        if source.university not in unis:
            report.problems.append(f"{source.university}: in registry but no data file")
            continue
        if source.manual or not source.targets:
            continue
        url = str(source.url)
        try:
            if url not in pages:
                pages[url] = fetch(url, source.parser)
        except Exception as err:  # noqa: BLE001 - report and keep the old data
            report.problems.append(f"{source.university}: could not fetch {url} ({err})")
            continue
        path, uni = unis[source.university]
        before = uni.model_dump_json()
        apply_source(source, pages[url], uni, today, report, hand_entered.get(source.university, set()))
        if uni.model_dump_json() != before:
            dirty.add(uni.id)

    if not only:
        for uni_id, (_, uni) in unis.items():
            for p in uni.programmes:
                if today - p.lastVerified > MANUAL_CHECK_AFTER:
                    report.manual.append(f"{uni.name}: {p.name} (last checked {p.lastVerified}) — {p.sourceUrl}")
            living = uni.livingCosts
            if living and today - living.lastVerified > MANUAL_CHECK_AFTER:
                report.manual.append(f"{uni.name}: living costs (last checked {living.lastVerified}) — {living.sourceUrl}")
        if with_fx:
            refresh_fx(data_dir, report, dry_run, today)
        # Only suggested: the countries' default rates are set by hand (some with reasons in their
        # notes, such as Switzerland's), so the monthly run never changes them itself.
        update_fee_increase_defaults(data_dir, [u for _, u in unis.values()], report, dry_run=True)

    if not dry_run:
        for uni_id in dirty:
            save_university(*unis[uni_id])
    return report


def summarise(report: Report) -> str:
    lines = ["## Fee data refresh", ""]
    flagged = [c for c in report.changes if c.flagged]
    if flagged:
        lines += [f"### ⚠️ Large changes (over {FLAG_THRESHOLD:.0%}), check these against the source", ""]
        lines += [f"- **{c.university}** {c.programme}, {c.what}: {c.old:,.0f} → {c.new:,.0f}" for c in flagged]
        lines.append("")
    normal = [c for c in report.changes if not c.flagged]
    if normal:
        lines += ["### Fee changes", "", "| University | Programme | Fee | Old | New | Change |", "|---|---|---|---:|---:|---:|"]
        lines += [
            f"| {c.university} | {c.programme} | {c.what} | {c.old:,.0f} | {c.new:,.0f} | {c.pct:+.1%} |" for c in normal
        ]
        lines.append("")
    if report.notes:
        lines += ["### Other updates", ""] + [f"- {n}" for n in report.notes] + [""]
    if report.problems:
        lines += ["### Scraper problems (old values kept)", ""] + [f"- {p}" for p in report.problems] + [""]
    if report.manual:
        lines += ["### Needs a manual check (not verified for 11+ months)", ""]
        lines += [f"- {m}" for m in report.manual] + [""]
    lines.append(f"Verified {len(report.verified)} programme(s) against their source pages.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print the summary without writing files")
    ap.add_argument("--only", help="only process this university id")
    ap.add_argument("--strict", action="store_true", help="exit with status 1 if any source had problems")
    ap.add_argument("--summary", type=Path, default=SUMMARY_PATH, help="where to write the PR summary")
    args = ap.parse_args(argv)

    registry = load_registry()
    report = run(registry, DATA_DIR, date.today(), dry_run=args.dry_run, only=args.only)
    summary = summarise(report)
    if args.dry_run:
        print(summary)
    else:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(summary)
        print(summary)
    return 1 if args.strict and report.problems else 0


if __name__ == "__main__":
    sys.exit(main())

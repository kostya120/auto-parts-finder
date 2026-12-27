#!/usr/bin/env python3
"""
Clean, deduplicate, convert, and summarize used/new auto parts listings.

Usage:
  python price_analyzer.py --input listings.json --rub-to-kzt 5.5 --format markdown
  python price_analyzer.py --input listings.json --rub-to-kzt 5.5 --usd-to-kzt 510 --format json
  cat listings.json | python price_analyzer.py --rub-to-kzt 5.5

Input: JSON list of objects. Fields:
  price (number, required), currency (KZT|RUB|USD, default KZT),
  segment (used_kz|used_ru|new_oem|new_aftermarket, default used_kz),
  url, site, city, condition, status (active|archived|sold|...),
  defect (bool), is_service (bool).
UTF-8 with or without BOM is accepted (Windows PowerShell friendly).
"""

import argparse
import io
import json
import statistics
import sys
from typing import Any, Dict, List, Optional, Tuple

# Native-currency prices that sellers use as "price on request" placeholders.
PLACEHOLDER_PRICES = {
    0, 1, 10, 50, 100, 111, 123, 500, 1000, 1111, 1234,
    11111, 12345, 111111, 123456, 999999, 1111111, 9999999,
}

SEGMENT_LABELS = {
    "used_kz": "Б/у оригинал — Казахстан (KZT)",
    "used_ru": "Б/у оригинал — Россия (RUB → ~KZT)",
    "new_oem": "Новый оригинал (для сравнения)",
    "new_aftermarket": "Новый аналог (для сравнения)",
}

ACTIVE_STATUSES = {"", "active", "available", "in_stock", "none"}

MIN_PRICE_KZT = 1000
OUTLIER_HIGH = 3.0
OUTLIER_LOW = 0.25
OUTLIER_MIN_N = 4


def fmt_int(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", " ")


def to_kzt(price: float, currency: str, rub_to_kzt: float, usd_to_kzt: Optional[float]) -> float:
    cur = currency.upper().strip()
    if cur == "KZT":
        return float(price)
    if cur == "RUB":
        return float(price) * rub_to_kzt
    if cur == "USD":
        if not usd_to_kzt:
            raise ValueError("usd_rate_not_provided (pass --usd-to-kzt)")
        return float(price) * usd_to_kzt
    raise ValueError(f"unsupported_currency:{currency}")


def currency_symbol(currency: str) -> str:
    return {"KZT": "₸", "RUB": "₽", "USD": "$"}.get(currency.upper().strip(), currency)


def reject(item: Dict[str, Any], reason: str, rejected: List[Dict[str, Any]]) -> None:
    item["reject_reason"] = reason
    rejected.append(item)


def filter_listings(
    items: List[Dict[str, Any]],
    rub_to_kzt: float,
    usd_to_kzt: Optional[float],
    allow_low_price: bool,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (valid_by_segment, defective_items, rejected_items)."""
    valid_by_segment: Dict[str, List[Dict[str, Any]]] = {k: [] for k in SEGMENT_LABELS}
    defective: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    seen_urls = set()

    for raw in items:
        if not isinstance(raw, dict):
            rejected.append({"raw": raw, "reject_reason": "not_an_object"})
            continue
        item = dict(raw)

        segment = str(item.get("segment") or "used_kz").strip().lower()
        if segment not in SEGMENT_LABELS:
            reject(item, f"unknown_segment:{segment}", rejected)
            continue
        item["segment"] = segment

        url = str(item.get("url") or "").strip()
        if url:
            norm_url = url.split("#")[0].rstrip("/").lower()
            if norm_url in seen_urls:
                reject(item, "duplicate_url", rejected)
                continue
            seen_urls.add(norm_url)

        status = str(item.get("status") or "active").strip().lower()
        if status not in ACTIVE_STATUSES:
            reject(item, f"inactive_status:{status}", rejected)
            continue

        if item.get("is_service"):
            reject(item, "repair_or_service_listing", rejected)
            continue

        currency = str(item.get("currency") or "KZT").strip().upper()
        try:
            price_num = float(item.get("price"))
        except (TypeError, ValueError):
            reject(item, "missing_or_invalid_price", rejected)
            continue

        if price_num <= 0 or (price_num == int(price_num) and int(price_num) in PLACEHOLDER_PRICES):
            reject(item, "placeholder_price", rejected)
            continue

        try:
            price_kzt = to_kzt(price_num, currency, rub_to_kzt, usd_to_kzt)
        except ValueError as exc:
            reject(item, str(exc), rejected)
            continue

        if not allow_low_price and price_kzt < MIN_PRICE_KZT:
            reject(item, "below_minimum_threshold", rejected)
            continue

        item["price"] = price_num
        item["currency"] = currency
        item["price_kzt"] = round(price_kzt)

        if item.get("defect"):
            defective.append(item)
            continue

        valid_by_segment[segment].append(item)

    return valid_by_segment, defective, rejected


def summarize_segment(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute working market range while flagging extreme outliers when N >= 4."""
    if not items:
        return {"count": 0, "clean_items": [], "outliers": []}

    sorted_items = sorted(items, key=lambda x: x["price_kzt"])
    med_kzt = statistics.median([x["price_kzt"] for x in sorted_items])

    clean: List[Dict[str, Any]] = []
    outliers: List[Dict[str, Any]] = []

    if len(sorted_items) >= OUTLIER_MIN_N and med_kzt > 0:
        for it in sorted_items:
            ratio = it["price_kzt"] / med_kzt
            if ratio > OUTLIER_HIGH or ratio < OUTLIER_LOW:
                flagged = dict(it)
                flagged["outlier_reason"] = f"ratio_to_median:{ratio:.2f}"
                outliers.append(flagged)
            else:
                clean.append(it)
        if not clean:
            clean, outliers = sorted_items, []
    else:
        clean = sorted_items

    clean_kzt = [x["price_kzt"] for x in clean]
    currencies = {x["currency"] for x in clean}
    native_currency = next(iter(currencies)) if len(currencies) == 1 else "KZT"
    native_vals = [x["price"] for x in clean] if native_currency != "KZT" else clean_kzt

    return {
        "count": len(clean),
        "native_currency": native_currency,
        "min_native": min(native_vals),
        "median_native": statistics.median(native_vals),
        "max_native": max(native_vals),
        "min_kzt": min(clean_kzt),
        "median_kzt": statistics.median(clean_kzt),
        "max_kzt": max(clean_kzt),
        "small_sample": len(clean) < 3,
        "clean_items": clean,
        "outliers": outliers,
    }


def render_markdown(
    summaries: Dict[str, Dict[str, Any]],
    defective: List[Dict[str, Any]],
    rejected: List[Dict[str, Any]],
    rub_to_kzt: float,
    usd_to_kzt: Optional[float],
) -> str:
    lines: List[str] = []
    all_clean: List[Dict[str, Any]] = []
    total_outliers = 0
    rows: List[str] = []

    for seg_key, label in SEGMENT_LABELS.items():
        stats = summaries.get(seg_key, {"count": 0, "outliers": []})
        total_outliers += len(stats.get("outliers", []))
        if stats["count"] == 0:
            continue
        all_clean.extend(stats["clean_items"])

        cur = stats["native_currency"]
        sym = currency_symbol(cur)
        if stats["count"] == 1:
            rng_native = f"{fmt_int(stats['min_native'])} {sym}"
            rng_kzt = f"{fmt_int(stats['min_kzt'])} ₸"
        else:
            rng_native = f"{fmt_int(stats['min_native'])} – {fmt_int(stats['max_native'])} {sym}"
            rng_kzt = f"{fmt_int(stats['min_kzt'])} – {fmt_int(stats['max_kzt'])} ₸"

        med_native = f"~{fmt_int(stats['median_native'])} {sym}"
        if cur != "KZT":
            rate = rub_to_kzt if cur == "RUB" else (usd_to_kzt or 0)
            range_cell = f"{rng_native} (~{rng_kzt})"
            med_cell = f"{med_native} (~{fmt_int(stats['median_kzt'])} ₸)"
            note = f"Объявл.: {stats['count']}, без доставки ТК (1 {sym} ≈ {rate:.2f} ₸)"
        else:
            range_cell = rng_native
            med_cell = med_native
            note = f"Проверено объявл.: {stats['count']}"
        if stats.get("small_sample"):
            note += " ⚠️ мало данных"

        rows.append(f"| **{label}** | `{range_cell}` | `{med_cell}` | {note} |")

    if rows:
        lines.append("| Сегмент | Рабочий диапазон | Медиана | Кол-во / Примечание |")
        lines.append("| :--- | :--- | :--- | :--- |")
        lines.extend(rows)
    else:
        lines.append("**Нет ни одного чистого живого объявления** — рабочий ценник не рассчитан. "
                     "Укажите это пользователю прямо и не придумывайте цену.")

    if all_clean:
        lines.append("")
        lines.append("#### Проверенные живые объявления")
        lines.append("| Площадка | Город | Состояние / комплектность | Цена | Ссылка |")
        lines.append("| :--- | :--- | :--- | :--- | :--- |")
        for it in all_clean:
            sym = currency_symbol(it["currency"])
            if it["currency"] != "KZT":
                price_str = f"{fmt_int(it['price'])} {sym} (~{fmt_int(it['price_kzt'])} ₸)"
            else:
                price_str = f"{fmt_int(it['price'])} {sym}"
            url = it.get("url", "")
            link = f"[Открыть]({url})" if url else "—"
            lines.append(
                f"| {it.get('site', '—')} | {it.get('city', '—')} | "
                f"{it.get('condition', '—')} | {price_str} | {link} |"
            )

    if defective:
        lines.append("")
        lines.append(
            f"*Отдельно найдено лотов с дефектами (не включены в рабочий ценник): {len(defective)} шт.*"
        )

    if rejected or total_outliers:
        reasons: Dict[str, int] = {}
        for r in rejected:
            key = str(r.get("reject_reason", "?")).split(":")[0]
            reasons[key] = reasons.get(key, 0) + 1
        detail = ", ".join(f"{k}: {v}" for k, v in sorted(reasons.items()))
        lines.append("")
        lines.append(
            f"*Отфильтровано объявлений: {len(rejected)} шт.{(' (' + detail + ')') if detail else ''}; "
            f"экстремальных выбросов: {total_outliers} шт.*"
        )
        bad_seg = [r for r in rejected if str(r.get("reject_reason", "")).startswith("unknown_segment")]
        if bad_seg:
            lines.append(
                f"*⚠️ {len(bad_seg)} объявл. с неизвестным `segment` — исправьте поле "
                f"(допустимо: {', '.join(SEGMENT_LABELS)}) и перезапустите.*"
            )

    return "\n".join(lines)


def load_input(path: Optional[str]) -> Any:
    if path:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    data = sys.stdin.buffer.read().decode("utf-8-sig")
    return json.loads(data)


def main() -> None:
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

    parser = argparse.ArgumentParser(description="Analyze and filter auto parts marketplace listings.")
    parser.add_argument("--input", help="Path to JSON file with listings (default: stdin)")
    parser.add_argument("--rub-to-kzt", type=float, required=True,
                        help="Current RUB to KZT exchange rate (check online first, e.g. 5.4)")
    parser.add_argument("--usd-to-kzt", type=float, default=None,
                        help="Current USD to KZT rate. Required only if USD listings are present.")
    parser.add_argument("--allow-low-price", action="store_true",
                        help="Allow parts cheaper than 1000 KZT (clips, gaskets, bolts)")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    args = parser.parse_args()

    if args.rub_to_kzt <= 0:
        raise SystemExit("--rub-to-kzt must be positive.")

    try:
        raw_items = load_input(args.input)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Cannot read input JSON: {exc}")

    if not isinstance(raw_items, list):
        raise SystemExit("Input JSON must be a list of listing objects.")

    valid_by_segment, defective, rejected = filter_listings(
        raw_items, rub_to_kzt=args.rub_to_kzt, usd_to_kzt=args.usd_to_kzt,
        allow_low_price=args.allow_low_price,
    )
    summaries = {seg: summarize_segment(items) for seg, items in valid_by_segment.items()}

    if args.format == "json":
        print(json.dumps(
            {"rub_to_kzt": args.rub_to_kzt, "usd_to_kzt": args.usd_to_kzt,
             "summaries": summaries, "defective": defective, "rejected": rejected},
            ensure_ascii=False, indent=2,
        ))
    else:
        print(render_markdown(summaries, defective, rejected, args.rub_to_kzt, args.usd_to_kzt))


if __name__ == "__main__":
    main()

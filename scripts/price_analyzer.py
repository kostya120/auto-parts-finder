#!/usr/bin/env python3
"""
Clean, deduplicate, convert, and summarize used/new auto parts listings.

Usage:
  python3 price_analyzer.py --input listings.json --rub-to-kzt 5.5 --format markdown
  cat listings.json | python3 price_analyzer.py --rub-to-kzt 5.5 --format json
"""

import argparse
import json
import statistics
import sys
from typing import Any, Dict, List, Tuple

PLACEHOLDER_PRICES = {
    0,
    1,
    10,
    50,
    100,
    111,
    123,
    1111,
    1234,
    11111,
    12345,
    111111,
    123456,
    999999,
    1111111,
    9999999,
}

SEGMENT_LABELS = {
    "used_kz": "Б/у оригинал — Казахстан (KZT)",
    "used_ru": "Б/у оригинал — Россия (RUB → ~KZT)",
    "new_oem": "Новый оригинал (для сравнения)",
    "new_aftermarket": "Новый аналог (для сравнения)",
}

ACTIVE_STATUSES = {"", "active", "available", "in_stock"}


def fmt_int(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", " ")


def to_kzt(price: float, currency: str, rub_to_kzt: float, usd_to_kzt: float) -> float:
    cur = currency.upper().strip()
    if cur == "KZT":
        return float(price)
    if cur == "RUB":
        return float(price) * rub_to_kzt
    if cur == "USD":
        return float(price) * usd_to_kzt
    raise ValueError(f"Unsupported currency: {currency}")


def currency_symbol(currency: str) -> str:
    return {"KZT": "₸", "RUB": "₽", "USD": "$"}.get(currency.upper().strip(), currency)


def filter_listings(
    items: List[Dict[str, Any]],
    rub_to_kzt: float,
    usd_to_kzt: float,
    allow_low_price: bool,
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return (valid_by_segment, defective_items, rejected_items)."""
    valid_by_segment: Dict[str, List[Dict[str, Any]]] = {k: [] for k in SEGMENT_LABELS}
    defective: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    seen_urls = set()

    for raw in items:
        item = dict(raw)
        url = (item.get("url") or "").strip()
        if url:
            norm_url = url.rstrip("/").lower()
            if norm_url in seen_urls:
                item["reject_reason"] = "duplicate_url"
                rejected.append(item)
                continue
            seen_urls.add(norm_url)

        status = str(item.get("status", "active")).strip().lower()
        if status not in ACTIVE_STATUSES:
            item["reject_reason"] = f"inactive_status:{status}"
            rejected.append(item)
            continue

        if item.get("is_service"):
            item["reject_reason"] = "repair_or_service_listing"
            rejected.append(item)
            continue

        price = item.get("price")
        currency = str(item.get("currency", "KZT")).strip().upper()
        try:
            price_num = float(price)
        except (TypeError, ValueError):
            item["reject_reason"] = "missing_or_invalid_price"
            rejected.append(item)
            continue

        if price_num <= 0 or int(round(price_num)) in PLACEHOLDER_PRICES:
            item["reject_reason"] = "placeholder_price"
            rejected.append(item)
            continue

        try:
            price_kzt = to_kzt(price_num, currency, rub_to_kzt, usd_to_kzt)
        except ValueError as exc:
            item["reject_reason"] = str(exc)
            rejected.append(item)
            continue

        if not allow_low_price and price_kzt < 1000:
            item["reject_reason"] = "below_minimum_threshold"
            rejected.append(item)
            continue

        item["price"] = price_num
        item["currency"] = currency
        item["price_kzt"] = round(price_kzt)

        if item.get("defect"):
            defective.append(item)
            continue

        segment = str(item.get("segment", "used_kz")).strip().lower()
        if segment not in valid_by_segment:
            valid_by_segment[segment] = []
        valid_by_segment[segment].append(item)

    return valid_by_segment, defective, rejected


def summarize_segment(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute working market range while flagging extreme outliers when N >= 4."""
    if not items:
        return {"count": 0, "clean_items": [], "outliers": []}

    sorted_items = sorted(items, key=lambda x: x["price_kzt"])
    kzt_values = [x["price_kzt"] for x in sorted_items]
    med_kzt = statistics.median(kzt_values)

    clean: List[Dict[str, Any]] = []
    outliers: List[Dict[str, Any]] = []

    if len(sorted_items) >= 4 and med_kzt > 0:
        for it in sorted_items:
            ratio = it["price_kzt"] / med_kzt
            if ratio > 3.0 or ratio < 0.25:
                flagged = dict(it)
                flagged["outlier_reason"] = f"ratio_to_median:{ratio:.2f}"
                outliers.append(flagged)
            else:
                clean.append(it)
        if not clean:
            clean = sorted_items
            outliers = []
    else:
        clean = sorted_items

    clean_kzt = [x["price_kzt"] for x in clean]
    currencies = {x["currency"] for x in clean}
    native_currency = next(iter(currencies)) if len(currencies) == 1 else "KZT"
    native_vals = (
        [x["price"] for x in clean] if native_currency != "KZT" else clean_kzt
    )

    return {
        "count": len(clean),
        "native_currency": native_currency,
        "min_native": min(native_vals),
        "median_native": statistics.median(native_vals),
        "max_native": max(native_vals),
        "min_kzt": min(clean_kzt),
        "median_kzt": statistics.median(clean_kzt),
        "max_kzt": max(clean_kzt),
        "clean_items": clean,
        "outliers": outliers,
    }


def render_markdown(
    summaries: Dict[str, Dict[str, Any]],
    defective: List[Dict[str, Any]],
    rejected: List[Dict[str, Any]],
    rub_to_kzt: float,
) -> str:
    lines: List[str] = []
    lines.append("| Сегмент | Рабочий диапазон | Медиана | Кол-во / Примечание |")
    lines.append("| :--- | :--- | :--- | :--- |")

    all_clean: List[Dict[str, Any]] = []
    total_outliers = 0

    for seg_key, label in SEGMENT_LABELS.items():
        stats = summaries.get(seg_key, {"count": 0})
        if stats["count"] == 0:
            continue
        all_clean.extend(stats["clean_items"])
        total_outliers += len(stats["outliers"])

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
            range_cell = f"{rng_native} (~{rng_kzt})"
            med_cell = f"{med_native} (~{fmt_int(stats['median_kzt'])} ₸)"
            note = f"Объявл.: {stats['count']}, без доставки ТК (1 ₽ ≈ {rub_to_kzt:.2f} ₸)"
        else:
            range_cell = rng_native
            med_cell = med_native
            note = f"Проверено объявл.: {stats['count']}"

        lines.append(f"| **{label}** | `{range_cell}` | `{med_cell}` | {note} |")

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
        lines.append("")
        lines.append(
            f"*Отфильтровано мусорных/неактивных объявлений: {len(rejected)} шт.; "
            f"экстремальных выбросов: {total_outliers} шт.*"
        )

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Analyze and filter auto parts marketplace listings."
    )
    parser.add_argument("--input", help="Path to JSON file with listings (default: stdin)")
    parser.add_argument(
        "--rub-to-kzt",
        type=float,
        required=True,
        help="Current RUB to KZT exchange rate (e.g., 5.4)",
    )
    parser.add_argument(
        "--usd-to-kzt",
        type=float,
        default=500.0,
        help="Optional USD to KZT exchange rate (default: 500.0)",
    )
    parser.add_argument(
        "--allow-low-price",
        action="store_true",
        help="Allow parts cheaper than 1000 KZT (e.g., clips, gaskets, bolts)",
    )
    parser.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format",
    )
    args = parser.parse_args()

    if args.input:
        with open(args.input, "r", encoding="utf-8") as fh:
            raw_items = json.load(fh)
    else:
        raw_items = json.load(sys.stdin)

    if not isinstance(raw_items, list):
        raise SystemExit("Input JSON must be a list of listing objects.")

    valid_by_segment, defective, rejected = filter_listings(
        raw_items,
        rub_to_kzt=args.rub_to_kzt,
        usd_to_kzt=args.usd_to_kzt,
        allow_low_price=args.allow_low_price,
    )
    summaries = {seg: summarize_segment(items) for seg, items in valid_by_segment.items()}

    if args.format == "json":
        print(
            json.dumps(
                {
                    "rub_to_kzt": args.rub_to_kzt,
                    "summaries": summaries,
                    "defective": defective,
                    "rejected": rejected,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(render_markdown(summaries, defective, rejected, args.rub_to_kzt))


if __name__ == "__main__":
    main()

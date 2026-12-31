"""Optional explanation boundary for structured analytical results."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import date, timedelta
from typing import Any, Protocol

import httpx
import polars as pl

GEMINI_REQUEST_TIMEOUT_SECONDS = 90.0
GEMINI_MAX_ATTEMPTS = 3
GEMINI_RETRY_DELAY_SECONDS = 2.0
GEMINI_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
INSIGHT_WINDOW_DAYS = 7
METRIC_CONTRACT_VERSION = "daily-basket-v2"


class InsightProvider(Protocol):
    def explain(self, payload: dict[str, Any]) -> str: ...


class DisabledInsightProvider:
    """Safe default: the product works without an AI provider."""

    def explain(self, payload: dict[str, Any]) -> str:
        del payload
        return ""


REFERENCE_BASKET_RULES = [
    ("Rice", "BERAS", "10 kg", lambda name: name.startswith("BERAS ")),
    ("Standard chicken", "AYAM", "1kg", lambda name: "AYAM BERSIH" in name),
    ("Chicken eggs", "TELUR", "30 biji", lambda name: "TELUR AYAM GRED" in name),
    ("Cooking oil", "MINYAK DAN LEMAK", "1kg", lambda name: name.startswith("MINYAK MASAK")),
    ("Wheat flour", "TEPUNG", "1kg", lambda name: "TEPUNG GANDUM" in name),
    ("Yellow onions", "BAWANG", "1kg", lambda name: name.startswith("BAWANG BESAR")),
    ("Potatoes", "UBI KENTANG", "1kg", lambda name: True),
    ("Cabbage", "SAYUR-SAYURAN", "1kg", lambda name: name.startswith("KUBIS BULAT")),
    ("Tomato", "SAYUR-SAYURAN", "1kg", lambda name: name == "TOMATO"),
    ("Kangkung", "SAYUR-SAYURAN", "1kg", lambda name: name == "KANGKUNG"),
]


def normalize_basket_unit(unit: object) -> str:
    """Ignore formatting differences while preserving the package size."""
    return "".join(str(unit or "").split()).lower()


def _median(values: list[float]) -> float:
    """Return a deterministic median for a non-empty list."""
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def metric_snapshot_id(contract: dict[str, Any]) -> str:
    """Return a stable identity for the validated metric contract."""
    encoded = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def build_daily_insight_payload(
    summary: pl.DataFrame,
    as_of: date,
    item_lookup: pl.DataFrame | None = None,
    complete_premise_count: int = 0,
) -> dict[str, Any]:
    """Create a small, deterministic payload for an optional explanation."""
    state_rows = summary.filter(pl.col("area_level") == "state")
    latest_date = state_rows.select(pl.col("metric_date").max()).item() if state_rows.height else None
    window_start = latest_date - timedelta(days=INSIGHT_WINDOW_DAYS - 1) if latest_date else None
    latest = (
        state_rows.filter(pl.col("metric_date").is_between(window_start, latest_date, closed="both"))
        if latest_date else state_rows
    )
    carry_window = (
        state_rows.filter(pl.col("metric_date").is_between(
            window_start - timedelta(days=INSIGHT_WINDOW_DAYS), latest_date, closed="both"
        ))
        if latest_date else state_rows
    )
    item_stats = (
        latest.group_by("item_code")
        .agg(pl.col("median_price").median().alias("median_price"))
        .sort("median_price", descending=True)
    )
    state_stats = (
        latest.group_by("state")
        .agg(
            pl.col("median_price").median().alias("median_price"),
            pl.col("item_code").n_unique().alias("items_observed"),
        )
        .sort("state")
    )
    item_lookup_map = {}
    if item_lookup is not None:
        item_lookup_map = {
            int(row["item_code"]): row
            for row in item_lookup.select("item_code", "item", "unit", "item_category").to_dicts()
        }
    state_median_reference = (
        float(state_stats.select(pl.col("median_price").median()).item()) if state_stats.height else None
    )
    state_rank = {
        row["state"]: rank
        for rank, row in enumerate(state_stats.sort(["median_price", "state"]).to_dicts(), start=1)
    }
    state_details = []
    for row in state_stats.to_dicts():
        state = row["state"]
        item_rows = (
            latest.filter(pl.col("state") == state)
            .group_by("item_code")
            .agg(pl.col("median_price").median().alias("median_price"))
            .sort(["median_price", "item_code"])
        )

        def named_item(item_row: dict[str, Any]) -> dict[str, Any]:
            code = int(item_row["item_code"])
            lookup_row = item_lookup_map.get(code, {})
            return {
                "item_code": code,
                "item": lookup_row.get("item", f"Item {code}"),
                "median_price": round(float(item_row["median_price"]), 2),
            }

        lowest_item = named_item(item_rows.row(0, named=True)) if item_rows.height else None
        highest_item = named_item(item_rows.row(-1, named=True)) if item_rows.height else None
        state_details.append({
            "state": state,
            "median_price": round(float(row["median_price"]), 2),
            "items_observed": int(row["items_observed"]),
            "rank_low_to_high": state_rank[state],
            "difference_from_state_median": (
                round(float(row["median_price"]) - state_median_reference, 2)
                if state_median_reference is not None else None
            ),
            "lowest_item": lowest_item,
            "highest_item": highest_item,
        })
    payload = {
        "as_of": as_of.isoformat(),
        "latest_metric_date": latest_date.isoformat() if latest_date else None,
        "states_observed": latest.select(pl.col("state").n_unique()).item() if latest.height else 0,
        "items_observed": item_stats.height,
        "state_median_reference": round(state_median_reference, 2) if state_median_reference is not None else None,
        "states": state_details,
        "highest_median_items": [
            {
                "item_code": int(row["item_code"]),
                "item": item_lookup_map.get(int(row["item_code"]), {}).get("item", f"Item {row['item_code']}"),
                "median_price": round(float(row["median_price"]), 2),
            }
            for row in item_stats.head(3).to_dicts()
        ],
        "lowest_median_items": [
            {
                "item_code": int(row["item_code"]),
                "item": item_lookup_map.get(int(row["item_code"]), {}).get("item", f"Item {row['item_code']}"),
                "median_price": round(float(row["median_price"]), 2),
            }
            for row in item_stats.tail(3).sort("median_price").to_dicts()
        ],
    }
    if item_lookup is not None and latest.height:
        lookup = item_lookup_map
        component_codes = {}
        for label, category, unit, name_rule in REFERENCE_BASKET_RULES:
            component_codes[label] = [
                code for code, row in lookup.items()
                if str(row["item_category"]) == category
                and normalize_basket_unit(row["unit"]) == normalize_basket_unit(unit)
                and name_rule(str(row["item"]).upper())
            ]

        basket_coverage_by_state = {}
        for state in latest.get_column("state").unique().sort().to_list():
            state_frame = latest.filter(pl.col("state") == state)
            observed_components = 0
            for codes in component_codes.values():
                if state_frame.filter(pl.col("item_code").is_in(codes)).height:
                    observed_components += 1
            basket_coverage_by_state[state] = {
                "reference_basket_items_observed": observed_components,
                "reference_basket_items_total": len(REFERENCE_BASKET_RULES),
                "reference_basket_days_observed": state_frame.select(pl.col("metric_date").n_unique()).item(),
            }
        payload["states"] = [
            {**row, **basket_coverage_by_state.get(row["state"], {})}
            for row in payload["states"]
        ]

        def basket_rows_for(
            frame: pl.DataFrame,
            reference_date=None,
        ) -> list[dict[str, Any]]:
            rows = []
            if not frame.height:
                return rows
            reference_date = reference_date or frame.select(pl.col("metric_date").max()).item()
            for state in frame.get_column("state").unique().sort().to_list():
                state_frame = frame.filter(pl.col("state") == state)
                component_prices = {}
                carried_forward_components = []
                for label, codes in component_codes.items():
                    matches = state_frame.filter(pl.col("item_code").is_in(codes))
                    if matches.height:
                        component_date = matches.select(pl.col("metric_date").max()).item()
                        component_prices[label] = round(float(
                            matches.filter(pl.col("metric_date") == component_date)
                            .get_column("median_price").median()
                        ), 2)
                        if component_date < reference_date:
                            carried_forward_components.append({
                                "component": label,
                                "observed_date": component_date.isoformat(),
                                "age_days": (reference_date - component_date).days,
                            })
                if len(component_prices) == len(REFERENCE_BASKET_RULES):
                    cheapest_component = min(component_prices.items(), key=lambda entry: (entry[1], entry[0]))
                    priciest_component = max(component_prices.items(), key=lambda entry: (entry[1], entry[0]))
                    rows.append({
                        "state": state,
                        "basket_median": round(sum(component_prices.values()), 2),
                        "component_prices": component_prices,
                        "lowest_component": {"item": cheapest_component[0], "median_price": cheapest_component[1]},
                        "highest_component": {"item": priciest_component[0], "median_price": priciest_component[1]},
                        **basket_coverage_by_state.get(state, {}),
                        "carried_forward_components": carried_forward_components,
                    })
            return rows

        basket_rows = basket_rows_for(carry_window, latest_date)
        if basket_rows:
            basket_reference = _median([row["basket_median"] for row in basket_rows])
            previous_rows = basket_rows_for(
                state_rows.filter(
                    pl.col("metric_date").is_between(
                        window_start - timedelta(days=INSIGHT_WINDOW_DAYS),
                        window_start - timedelta(days=1),
                        closed="both",
                    )
                )
            )
            previous_by_state = {row["state"]: row["basket_median"] for row in previous_rows}
            payload["reference_basket"] = {
                "components": [label for label, *_ in REFERENCE_BASKET_RULES],
                "complete_states": len(basket_rows),
                "period": (
                    f"{INSIGHT_WINDOW_DAYS} calendar days ending {latest_date.isoformat()} "
                    f"({latest.select(pl.col('metric_date').n_unique()).item()} observed days)"
                ),
                "basket_median_reference": round(basket_reference, 2),
                "previous_period": f"prior {INSIGHT_WINDOW_DAYS} days",
                "lowest": min(basket_rows, key=lambda row: (row["basket_median"], row["state"])),
                "highest": max(basket_rows, key=lambda row: (row["basket_median"], row["state"])),
                "complete_baskets_with_fewer_than_7_days": [
                    {
                        "state": row["state"],
                        "days_observed": row["reference_basket_days_observed"],
                        "items_observed": row["reference_basket_items_observed"],
                    }
                    for row in basket_rows
                    if row["reference_basket_days_observed"] < INSIGHT_WINDOW_DAYS
                ],
            }
            payload["states"] = [
                {
                    **row,
                    **next((basket for basket in basket_rows if basket["state"] == row["state"]), {}),
                    "basket_difference_from_reference": next(
                        (
                            round(basket["basket_median"] - basket_reference, 2)
                            for basket in basket_rows
                            if basket["state"] == row["state"]
                        ),
                        None,
                    ),
                    "basket_change_7d": next(
                        (
                            round(basket["basket_median"] - previous_by_state[basket["state"]], 2)
                            for basket in basket_rows
                            if basket["state"] == row["state"] and basket["state"] in previous_by_state
                        ),
                        None,
                    ),
                }
                for row in payload["states"]
            ]
    basket = payload.get("reference_basket", {})
    observed_dates = sorted(latest.get_column("metric_date").unique().to_list()) if latest.height else []
    contract = {
        "contract_version": METRIC_CONTRACT_VERSION,
        "period": "daily",
        "calendar_window_days": INSIGHT_WINDOW_DAYS,
        "window_start": window_start.isoformat() if window_start else None,
        "window_end": latest_date.isoformat() if latest_date else None,
        "observed_dates": [value.isoformat() for value in observed_dates],
        "observed_day_count": len(observed_dates),
        "item_count": len(basket.get("components", [])),
        "complete_state_count": int(basket.get("complete_states", 0)),
        "complete_premise_count": complete_premise_count,
        "basket_median": basket.get("basket_median_reference"),
    }
    payload["metric_contract"] = contract
    payload["metric_snapshot_id"] = metric_snapshot_id(contract)
    return payload


def build_monthly_insight_payload(
    current: pl.DataFrame,
    previous: pl.DataFrame,
    metric_month: date,
    prior_insights: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a compact month-over-month payload for the optional AI explanation."""
    def state_values(frame: pl.DataFrame) -> dict[str, float]:
        rows = frame.filter(pl.col("area_level") == "state")
        return {
            row["state"]: round(float(row["median_price"]), 2)
            for row in rows.group_by("state").agg(pl.col("median_price").median()).to_dicts()
        }

    def item_values(frame: pl.DataFrame) -> dict[int, float]:
        rows = frame.filter(pl.col("area_level") == "state")
        return {
            int(row["item_code"]): round(float(row["median_price"]), 2)
            for row in rows.group_by("item_code").agg(pl.col("median_price").median()).to_dicts()
        }

    current_states, previous_states = state_values(current), state_values(previous)
    current_items, previous_items = item_values(current), item_values(previous)
    reference = round(_median(list(current_states.values())), 2) if current_states else None
    states = [
        {
            "state": state,
            "median_price": value,
            "change_from_previous_month": round(value - previous_states[state], 2)
            if state in previous_states else None,
            "difference_from_monthly_reference": round(value - reference, 2)
            if reference is not None else None,
        }
        for state, value in sorted(current_states.items())
    ]
    item_changes = [
        {"item_code": code, "change": round(value - previous_items[code], 2)}
        for code, value in current_items.items() if code in previous_items
    ]
    item_changes.sort(key=lambda row: (-abs(row["change"]), row["item_code"]))
    return {
        "as_of": metric_month.isoformat(),
        "latest_metric_month": metric_month.isoformat(),
        "previous_metric_month": previous.select(pl.col("metric_month").max()).item().isoformat()
        if previous.height else None,
        "states": states,
        "monthly_reference": reference,
        "largest_item_changes": item_changes[:5],
        "prior_insights": prior_insights or [],
    }


def fallback_explanation(payload: dict[str, Any]) -> str:
    """Provide useful copy when no external AI provider is configured."""
    basket = payload.get("reference_basket")
    if basket:
        lowest, highest = basket["lowest"], basket["highest"]
        low_day_states = basket.get("complete_baskets_with_fewer_than_7_days", [])
        coverage_note = ""
        if low_day_states:
            examples = ", ".join(
                f"{row['state']} ({row['days_observed']} observed day(s))"
                for row in low_day_states[:3]
            )
            suffix = " and other states" if len(low_day_states) > 3 else ""
            coverage_note = (
                f" This is a directional view rather than a full day-by-day picture: {examples}{suffix} "
                "had fewer than seven observed days, so the comparison should be read with some care."
            )
        return (
            f"For households watching their grocery budget, the latest {len(basket['components'])}-item basket "
            f"estimates range from RM {lowest['basket_median']:.2f} in {lowest['state']} to "
            f"RM {highest['basket_median']:.2f} in {highest['state']}. That gap gives a useful sense of how much "
            f"shopping costs can vary by location; the figures come from PriceCatcher observations, not AI.{coverage_note}"
        )
    return (
        "The latest PriceCatcher observations do not yet support a full reference-basket comparison. "
        "Some items or locations are still missing, so this view will become more useful as new observations arrive."
    )


def fallback_state_explanations(payload: dict[str, Any]) -> dict[str, str]:
    """Create state notes without making unsupported causal claims."""
    states = payload.get("states", [])
    if not states:
        return {}
    value_key = "basket_median" if all(row.get("basket_median") is not None for row in states) else "median_price"
    median = _median([float(row[value_key]) for row in states])
    return {
        row["state"]: (
            f"{row['state']} has a complete reference-basket median of RM {row[value_key]:.2f}. "
            f"This is {'above' if row[value_key] >= median else 'below'} the cross-state basket median."
        )
        for row in states
    }


class GeminiInsightProvider:
    """Small Gemini API adapter; it receives summaries, never raw observations."""

    def __init__(self, api_key: str, model: str) -> None:
        self.api_key = api_key
        self.model = model

    def explain(self, payload: dict[str, Any]) -> str:
        prompt = (
            "Write one concise, factual insight for a public Malaysian food-price dashboard. "
            "Use only the supplied JSON. Do not calculate new metrics, invent item names, "
            "or imply causation. Return plain text in no more than two sentences.\n\n"
            f"JSON:\n{payload}"
        )
        response = _post_gemini_request(
            self.api_key,
            self.model,
            {"contents": [{"parts": [{"text": prompt}]}]},
        )
        response.raise_for_status()
        data = response.json()
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()


def log_available_gemini_models(api_key: str) -> None:
    """Print safe model metadata when the configured model cannot be found."""
    try:
        response = httpx.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"key": api_key},
            timeout=GEMINI_REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        models = response.json().get("models", [])
        supported = [
            {
                "name": model.get("name"),
                "methods": model.get("supportedGenerationMethods", []),
            }
            for model in models
            if "generateContent" in model.get("supportedGenerationMethods", [])
        ]
        print(f"Gemini models supporting generateContent: {json.dumps(supported, separators=(',', ':'))}")
    except (httpx.HTTPError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        print(f"Gemini model discovery failed ({type(error).__name__}); using rule_based fallback.")


def generate_insight(payload: dict[str, Any]) -> tuple[str, str, str | None]:
    """Return text, provider label, and model without making AI mandatory."""
    provider_name = os.getenv("AI_PROVIDER", "disabled").strip().lower()
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", "gemini-3.6-flash").strip()
    if provider_name == "gemini" and api_key:
        try:
            return GeminiInsightProvider(api_key, model).explain(payload), "gemini", model
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
            pass
    return fallback_explanation(payload), "rule_based", None


def _post_gemini_request(api_key: str, model: str, request_body: dict[str, Any]) -> httpx.Response:
    """Call Gemini with bounded retries for timeouts and transient API errors."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    last_error: Exception | None = None
    for attempt in range(1, GEMINI_MAX_ATTEMPTS + 1):
        try:
            response = httpx.post(
                url,
                params={"key": api_key},
                json=request_body,
                timeout=GEMINI_REQUEST_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            if attempt > 1:
                print(f"Gemini request succeeded on retry {attempt}/{GEMINI_MAX_ATTEMPTS}.")
            return response
        except httpx.HTTPStatusError as error:
            status_code = error.response.status_code
            if status_code == 429 and _is_daily_quota_error(error.response):
                print("Gemini daily quota appears exhausted; skipping retries and using rule_based fallback.")
                raise
            if status_code not in GEMINI_RETRYABLE_STATUS_CODES:
                raise
            last_error = error
            print(f"Gemini request attempt {attempt}/{GEMINI_MAX_ATTEMPTS} returned HTTP {status_code}.")
        except (httpx.TimeoutException, httpx.NetworkError) as error:
            last_error = error
            print(
                f"Gemini request attempt {attempt}/{GEMINI_MAX_ATTEMPTS} failed with "
                f"{type(error).__name__}."
            )
        if attempt < GEMINI_MAX_ATTEMPTS:
            time.sleep(GEMINI_RETRY_DELAY_SECONDS * attempt)
    assert last_error is not None
    raise last_error


def _is_daily_quota_error(response: httpx.Response) -> bool:
    """Avoid retrying a daily quota failure that cannot recover immediately."""
    try:
        body = response.json()
        error_body = body.get("error", {}) if isinstance(body, dict) else {}
    except (ValueError, TypeError):
        return False
    detail = json.dumps(error_body).lower()
    return "quota" in detail or "daily" in detail or "resource_exhausted" in detail


def _parse_gemini_bundle(response_text: str) -> dict[str, Any]:
    """Parse Gemini JSON while tolerating harmless surrounding text or code fences."""
    cleaned = response_text.replace("```json", "").replace("```", "").strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("response did not contain a JSON object")
    try:
        bundle = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as error:
        raise ValueError(f"response contained invalid JSON: {error.msg}") from error
    if not isinstance(bundle, dict):
        raise ValueError("response JSON was not an object")
    if not isinstance(bundle.get("general"), str):
        raise ValueError("response JSON is missing a general string")
    states = bundle.get("states")
    if isinstance(states, list):
        states = {
            entry["state"]: entry["insight"]
            for entry in states
            if isinstance(entry, dict)
            and isinstance(entry.get("state"), str)
            and isinstance(entry.get("insight"), str)
        }
    if not isinstance(states, dict) or not all(
        isinstance(state, str) and isinstance(insight, str) for state, insight in states.items()
    ):
        raise ValueError("response JSON is missing a valid states mapping")
    return {"general": bundle["general"], "states": states}


def generate_insight_bundle(
    payload: dict[str, Any],
    insight_type: str = "daily_summary",
) -> tuple[dict[str, Any], str, str | None, str | None]:
    """Return notes, provider metadata, and an optional fallback reason."""
    provider_name = os.getenv("AI_PROVIDER", "disabled").strip().lower()
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", "gemini-3.6-flash").strip()
    if insight_type == "monthly_summary":
        fallback = {
            "general": "Monthly insight is based on the latest month compared with the previous month; the direction is more useful than a single-day reading.",
            "states": {
                row["state"]: f"{row['state']} was {('up' if (row.get('change_from_previous_month') or 0) > 0 else 'down' if (row.get('change_from_previous_month') or 0) < 0 else 'steady')} by RM {abs(row.get('change_from_previous_month') or 0):.2f} from the previous month."
                for row in payload.get("states", [])
            },
        }
    else:
        fallback = {"general": fallback_explanation(payload), "states": fallback_state_explanations(payload)}
    if provider_name != "gemini" or not api_key:
        return fallback, "rule_based", None, "gemini_not_configured"
    prompt = (
        "Return valid JSON only with keys general and states. Write concise, factual insights "
        "for a Malaysian grocery-price dashboard, using plain everyday language and a warm, "
        "practical tone that recognizes household grocery-budget trade-offs without stereotypes. "
        "Use only the supplied JSON; do not calculate new metrics, invent item names, "
        "mention item codes, or imply causation. The general value should be at most two "
        "sentences. Prefer complete reference-basket metrics when available: explain the "
        "state's basket position, distance from the cross-state basket reference, and "
        "the supplied highest or lowest basket component. If basket_change_7d is present, "
        "say whether the basket rose or fell over the prior seven-day period. Each state value should be one "
        "or two human, analytical sentences: say what stands out, not merely what the "
        "numbers are. Treat reference_basket_items_observed and reference_basket_days_observed "
        "as coverage indicators, not prices. If a state has fewer than all "
        "reference_basket_items_total items, explicitly say that its basket is incomplete. "
        "If reference_basket_days_observed is below seven, explicitly say that the basket uses "
        "fewer than seven observed days. Always mention the observed item/day coverage when it "
        "qualifies the comparison, and do not describe a tracked-item median as a complete "
        "basket. If carried_forward_components is non-empty, disclose that those components "
        "use the latest known prices and are carried forward. Make the state notes feel genuinely distinct: "
        "choose the strongest supplied angle for each state—standout high or low position, closeness to the "
        "reference, recent rise or fall, an unusually high or low basket component, or a meaningful coverage "
        "qualification. Use at least one state-specific fact beyond its headline price, vary sentence openings, "
        "and do not make every note follow the pattern '[state] has ...; this is above/below ...'. For the general value, lead with the most meaningful "
        "price pattern or practical implication for a household. Do not lead with a data-quality statistic, repeat "
        "the prompt, or use phrases like 'because all states have data' or 'fewer than seven observed days' as the "
        "main insight. If coverage qualifies the interpretation, explain it briefly in a second sentence using normal "
        "language such as 'this is a directional view, not a full day-by-day picture'. Inspect "
        "reference_basket.complete_baskets_with_fewer_than_7_days and disclose that coverage "
        "is uneven when it is non-empty; do not imply every state has seven days of observations "
        "just because it has all basket items. Always write monetary values "
        "with the RM prefix and two decimal places; RM is Malaysian ringgit (MYR). Write "
        "percentage changes with the % sign, and label counts as observations, items, or "
        "states. Never leave a bare number whose unit could be unclear.\n\n"
        + ("For this monthly summary, focus on month-over-month direction, whether movement is broad or concentrated, and how a longer pattern affects household budgets. Use prior insights only as narrative context; current JSON metrics are authoritative. " if insight_type == "monthly_summary" else "")
        + f"JSON:\n{json.dumps(payload, separators=(',', ':'))}"
    )
    try:
        response = _post_gemini_request(
            api_key,
            model,
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "temperature": 0.3,
                },
            },
        )
        response_body = response.json()
        candidates = response_body.get("candidates", [])
        if not candidates:
            prompt_feedback = response_body.get("promptFeedback", {})
            raise ValueError(
                "response had no candidates; "
                f"prompt_feedback={json.dumps(prompt_feedback, separators=(',', ':'))[:180]}"
            )
        candidate = candidates[0]
        parts = candidate.get("content", {}).get("parts", [])
        response_text = next(
            (
                part.get("text")
                for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ),
            None,
        )
        if not response_text:
            raise ValueError(
                "response had no text; "
                f"finish_reason={candidate.get('finishReason', 'unknown')}"
            )
        bundle = _parse_gemini_bundle(response_text)
        return bundle, "gemini", model, None
    except httpx.HTTPStatusError as error:
        print(f"Gemini insight request failed with HTTP {error.response.status_code}; using rule_based fallback.")
        if error.response.status_code == 404:
            log_available_gemini_models(api_key)
        return fallback, "rule_based", None, f"http_{error.response.status_code}"
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as error:
        reason = f"{type(error).__name__}: {str(error).strip()}".strip()[:240]
        print(f"Gemini insight response was unusable ({reason}); using rule_based fallback.")
        return fallback, "rule_based", None, reason

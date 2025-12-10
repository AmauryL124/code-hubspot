import os
import requests
from typing import List, Optional

# Taux (1 unit DEAL currency = X units COMPANY currency)
DEFAULT_RATES = {
    "EUR": 1.00,
    "USD": 0.92,
    "GBP": 1.17,
    "CHF": 1.06,
    "CAD": 0.68,
    "SGD": 0.68,
    "DKK": 0.13,
}

# Multipliers to annualize/de-annualize recurring pricing
FREQUENCY_MULTIPLIERS = {
    "WEEKLY": 52,
    "BIWEEKLY": 26,
    "MONTHLY": 12,
    "QUARTERLY": 4,
    "PER_SIX_MONTHS": 2,
    "ANNUALLY": 1,
    "PER_TWO_YEARS": 0.5,
    "PER_THREE_YEARS": 1 / 3,
    "PER_FOUR_YEARS": 0.25,
    "PER_FIVE_YEARS": 0.2,
}


def get_associated_line_item_ids(deal_id: str, api_key: str) -> List[str]:
    url = f"https://api.hubapi.com/crm/v3/objects/deals/{deal_id}/associations/line_items"
    headers = {"Authorization": f"Bearer {api_key}", "accept": "application/json"}
    resp = requests.get(url, headers=headers, params={"limit": 100})
    resp.raise_for_status()
    return [str(r["id"]) for r in resp.json().get("results", [])]


def batch_read_line_items(ids: List[str], api_key: str, props: List[str]):
    out = []
    headers = {
        "Authorization": f"Bearer {api_key}",
        "accept": "application/json",
        "content-type": "application/json",
    }
    for i in range(0, len(ids), 100):
        batch = ids[i : i + 100]
        payload = {"inputs": [{"id": str(x)} for x in batch], "properties": props}
        r = requests.post(
            "https://api.hubapi.com/crm/v3/objects/line_items/batch/read",
            headers=headers,
            json=payload,
        )
        r.raise_for_status()
        out.extend(r.json().get("results", []))
    return out


def patch_line_item_property(line_item_id: str, api_key: str, prop_name: str, value):
    url = f"https://api.hubapi.com/crm/v3/objects/line_items/{line_item_id}"
    headers = {"Authorization": f"Bearer {api_key}", "content-type": "application/json"}
    payload = {"properties": {prop_name: str(value)}}
    r = requests.patch(url, headers=headers, json=payload)
    r.raise_for_status()
    return r.json()


def safe_float(v: Optional[str]):
    try:
        return float(v)
    except Exception:
        return None


def apply_recurring_frequency_pricing(amount: Optional[float], frequency: Optional[str]) -> Optional[float]:
    """Scale the amount depending on recurring billing frequency."""
    if amount is None or not frequency:
        return amount
    freq_key = frequency.strip().upper()
    multiplier = FREQUENCY_MULTIPLIERS.get(freq_key)
    if multiplier is None:
        return amount
    return amount * multiplier


def main(event):
    api_key = os.getenv("private_app_key_workflows")
    if not api_key:
        raise Exception("Missing private_app_key_workflows env var")

    inputs = event.get("inputFields", {})
    deal_id = inputs.get("hs_object_id")
    deal_currency = (inputs.get("deal_currency_code") or "").upper()
    company_currency = (inputs.get("company_currency_code") or "EUR").upper()
    # optional override of rates (JSON string or dict)
    user_rates = inputs.get("exchange_rates")

    if not deal_id or not deal_currency:
        raise Exception("Missing hs_object_id or deal_currency_code")

    rates = dict(DEFAULT_RATES)
    if user_rates:
        try:
            import json

            ur = json.loads(user_rates) if isinstance(user_rates, str) else user_rates
            rates.update({k.upper(): float(v) for k, v in ur.items()})
        except Exception:
            pass

    if company_currency not in rates:
        rates[company_currency] = 1.0
    rate = rates.get(deal_currency, 1.0)  # fallback to 1.0 if unknown

    # 1) get line item ids
    line_item_ids = get_associated_line_item_ids(deal_id, api_key)

    if not line_item_ids:
        return {"outputFields": {"message": "no line items associated", "num_line_items": 0}}

    # 2) read amount property for line items
    line_items = batch_read_line_items(line_item_ids, api_key, props=["amount", "recurringbillingfrequency"])

    results = []
    converted = 0
    missing = 0
    errors = []

    for li in line_items:
        lid = li.get("id")
        props = li.get("properties", {}) or {}
        amt = safe_float(props.get("amount"))
        frequency = props.get("recurringbillingfrequency")
        if amt is None:
            missing += 1
            results.append(
                {
                    "id": lid,
                    "amount": None,
                    "frequency": frequency,
                    "net_price_in_company_currency": None,
                    "note": "missing amount",
                }
            )
            continue

        adjusted_amount = apply_recurring_frequency_pricing(amt, frequency)
        net = round(adjusted_amount * rate, 2)
        try:
            patch_line_item_property(lid, api_key, "net_price_in_company_currency", net)
            converted += 1
            results.append(
                {
                    "id": lid,
                    "amount": amt,
                    "adjusted_amount": adjusted_amount,
                    "frequency": frequency,
                    "net_price_in_company_currency": net,
                }
            )
        except Exception as e:
            errors.append({"id": lid, "error": str(e)})
            results.append(
                {
                    "id": lid,
                    "amount": amt,
                    "adjusted_amount": adjusted_amount,
                    "frequency": frequency,
                    "net_price_in_company_currency": None,
                    "note": "patch_failed",
                }
            )

    return {
        "outputFields": {
            "deal_id": deal_id,
            "deal_currency": deal_currency,
            "company_currency": company_currency,
            "used_rate": rate,
            "num_line_items": len(line_item_ids),
            "num_converted": converted,
            "num_missing_amount": missing,
            "num_errors": len(errors),
            "errors": errors,
            "results": results,
        }
    }

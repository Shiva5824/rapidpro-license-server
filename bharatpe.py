import time
import requests

from db import get_setting


def is_bharatpe_configured() -> bool:
    return bool(get_setting("bharatpe_merchant_id") and get_setting("bharatpe_token"))


def verify_bharatpe_utr(utr: str, expected_amount: int) -> tuple[bool, str, dict]:
    """
    Verifies a 12-digit UPI UTR against BharatPe's Merchant QR transaction list.
    Returns (matched, reason, tx_info):
      - (True, 'matched', tx_dict)
      - (False, 'not_configured', {})
      - (False, 'token_expired', {})
      - (False, 'amount_mismatch:<paid>', tx_dict)
      - (False, 'not_found_yet', {})
      - (False, 'api_error:<msg>', {})
    """
    clean_utr = str(utr or "").strip()
    merchant_id = get_setting("bharatpe_merchant_id")
    token = get_setting("bharatpe_token")
    cookie = get_setting("bharatpe_cookie")

    if not merchant_id or not token:
        return False, "not_configured", {}

    now_ms = int(time.time() * 1000)
    params = {
        "module": "PAYMENT_QR",
        "merchantId": merchant_id,
        "sDate": now_ms - (72 * 3600 * 1000),  # look back 72 hours
        "eDate": now_ms + (3600 * 1000),
    }
    headers = {
        "token": token,
        "Accept": "application/json, text/plain, */*",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Origin": "https://enterprise.bharatpe.in",
        "Referer": "https://enterprise.bharatpe.in/",
    }
    if cookie:
        headers["cookie"] = cookie

    try:
        res = requests.get(
            "https://payments-tesseract.bharatpe.in/api/v1/merchant/transactions",
            params=params,
            headers=headers,
            timeout=10,
        )
        if res.status_code in (401, 403):
            return False, "token_expired", {}
        if not res.ok:
            return False, f"api_error:HTTP_{res.status_code}", {}

        payload = res.json() or {}
        data_obj = payload.get("data")
        if isinstance(data_obj, dict):
            tx_list = data_obj.get("transactions") or data_obj.get("collections") or []
        elif isinstance(data_obj, list):
            tx_list = data_obj
        else:
            tx_list = payload.get("transactions") or []

        for tx in tx_list:
            if not isinstance(tx, dict):
                continue
            tx_utr = str(
                tx.get("bankReferenceNo")
                or tx.get("utr")
                or tx.get("upiTxnId")
                or ""
            ).strip()
            if tx_utr != clean_utr:
                continue

            tx_status = str(tx.get("status") or tx.get("paymentStatus") or "").upper()
            if tx_status and tx_status not in ("SUCCESS", "COMPLETED", "PAID", "APPROVED"):
                continue

            try:
                paid_amount = float(tx.get("amount") or 0)
            except Exception:
                paid_amount = 0.0

            if paid_amount + 0.01 < float(expected_amount):
                return False, f"amount_mismatch:{paid_amount:g}", tx

            return True, "matched", {
                "utr": tx_utr,
                "amount": paid_amount,
                "payer_name": str(tx.get("payerName") or tx.get("customerName") or "").strip(),
                "payer_vpa": str(tx.get("payerHandle") or tx.get("vpa") or "").strip(),
            }

        return False, "not_found_yet", {}
    except Exception as exc:
        print(f"BharatPe UTR check error: {exc}", flush=True)
        return False, f"api_error:{exc}", {}

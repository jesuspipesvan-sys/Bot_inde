import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import requests


class PandaMovilClient:
    BASE_URL = "https://pandamovil.mx"
    ORDERS_PATH = "/api-proxy/api/public/ecommerce/orders"
    STRIPE_INIT_PATH = "/api-proxy/api/ecommerce/stripe/init"
    CATALOG_TYPE_PATH = "/api-proxy/api/odoo/product/findbytype"
    CATALOG_PLANS_PATH = "/api-proxy/api/public/ecommerce/plans"

    # Respaldo conocido del catálogo capturado para planes de $149 MXN
    DEFAULT_FALLBACK_OFFERS: Dict[int, int] = {
        149: 86,
    }

    def __init__(
        self,
        company_id: int = 1,
        timeout: float = 25.0,
        rate_limit_extra_seconds: int = 15,
        min_rate_limit_wait: int = 65,
        max_rate_limit_wait: int = 180,
        max_retries: int = 2,
        retry_backoff_seconds: float = 4.0,
        proxy: Optional[str] = None,
        debug_catalog: bool = False,
    ) -> None:
        self.company_id = company_id
        self.timeout = timeout
        self.rate_limit_extra_seconds = rate_limit_extra_seconds
        self.min_rate_limit_wait = min_rate_limit_wait
        self.max_rate_limit_wait = max_rate_limit_wait
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.debug_catalog = debug_catalog

        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": self.BASE_URL,
                "Referer": f"{self.BASE_URL}/tienda/",
                "User-Agent": (
                    "Mozilla/5.0 (Linux; Android 14; Mobile) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Mobile Safari/537.36"
                ),
                "odoocompanyid": str(self.company_id),
                "platform": "web",
            }
        )

        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

        self._catalog_cache: Optional[List[Dict[str, Any]]] = None
        self._catalog_ts: float = 0.0
        self._cache_ttl: float = 300.0

    def _url(self, path: str) -> str:
        return f"{self.BASE_URL}{path}"

    @staticmethod
    def _parse_payload(resp: requests.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return {"raw_text": resp.text}

    def _compute_rate_limit_wait(self, message: str, resp: requests.Response) -> int:
        match = re.search(r"(\d+)\s*seg", message, flags=re.IGNORECASE)
        base_wait = int(match.group(1)) if match else 0

        if base_wait <= 0:
            retry_after = resp.headers.get("Retry-After")
            if retry_after and retry_after.isdigit():
                base_wait = int(retry_after)

        if base_wait <= 0:
            base_wait = self.min_rate_limit_wait

        wait_seconds = base_wait + self.rate_limit_extra_seconds
        wait_seconds = max(wait_seconds, self.min_rate_limit_wait)
        wait_seconds = min(wait_seconds, self.max_rate_limit_wait)
        return wait_seconds

    def _collect_dicts_recursive(self, node: Any, out: List[Dict[str, Any]]) -> None:
        if isinstance(node, list):
            for elem in node:
                self._collect_dicts_recursive(elem, out)
        elif isinstance(node, dict):
            has_id = any(k in node for k in ("id", "offer_id", "product_id"))
            has_price = any(
                k in node for k in ("total_price", "amount", "price", "unit_price", "precio")
            )
            if has_id or has_price:
                out.append(node)
            for val in node.values():
                if isinstance(val, (list, dict)):
                    self._collect_dicts_recursive(val, out)

    def get_catalog(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        now = time.time()
        if (
            not force_refresh
            and self._catalog_cache is not None
            and (now - self._catalog_ts) < self._cache_ttl
        ):
            return self._catalog_cache

        items: List[Dict[str, Any]] = []

        endpoints: List[Tuple[str, Dict[str, Any]]] = [
            (self.CATALOG_TYPE_PATH, {"type": "Movilidad", "family_type": "Panda"}),
            (self.CATALOG_PLANS_PATH, {"company_id": self.company_id}),
        ]

        for path, params in endpoints:
            try:
                resp = self.session.get(
                    self._url(path),
                    params=params,
                    timeout=self.timeout,
                )
                if resp.ok:
                    parsed = self._parse_payload(resp)
                    self._collect_dicts_recursive(parsed, items)
                    if self.debug_catalog:
                        print(f"[DEBUG CATALOG] {path} -> {len(items)} nodos acumulados")
            except requests.RequestException as exc:
                if self.debug_catalog:
                    print(f"[DEBUG CATALOG] Error en {path}: {exc}")

        self._catalog_cache = items
        self._catalog_ts = now
        return items

    @staticmethod
    def _extract_price(item: Dict[str, Any]) -> Optional[float]:
        for key in ("total_price", "amount", "price", "unit_price", "precio"):
            val = item.get(key)
            if val is None or val == "":
                continue
            try:
                cleaned = str(val).replace("$", "").replace(",", "").strip()
                return float(cleaned)
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _extract_offer_id(item: Dict[str, Any]) -> Optional[int]:
        for key in ("offer_id", "id", "product_id"):
            val = item.get(key)
            if val is None or val == "":
                continue
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
        return None

    def resolve_offer_id(
        self,
        preferred_offer_id: Optional[int] = None,
        amount_mxn: float = 149.0,
        sim_type: str = "esim",
    ) -> int:
        catalog = self.get_catalog()
        available_ids = set()
        matched_by_amount: List[int] = []

        for item in catalog:
            oid = self._extract_offer_id(item)
            if oid is None:
                continue

            if item.get("available") is False or item.get("is_active") is False or item.get("active") is False:
                continue

            available_ids.add(oid)

            price = self._extract_price(item)
            if price is not None and abs(price - float(amount_mxn)) < 0.05:
                item_sim = str(item.get("sim_type") or item.get("tipo_sim") or "").lower()
                if not item_sim or sim_type.lower() in item_sim:
                    matched_by_amount.append(oid)

        if self.debug_catalog:
            print(
                f"[DEBUG RESOLVE] available_ids={sorted(available_ids)} "
                f"matched_by_amount({amount_mxn})={matched_by_amount}"
            )

        if preferred_offer_id is not None and preferred_offer_id != 84:
            if not available_ids or preferred_offer_id in available_ids:
                return preferred_offer_id

        if matched_by_amount:
            return matched_by_amount[0]

        fallback = self.DEFAULT_FALLBACK_OFFERS.get(int(round(amount_mxn)))
        if fallback is not None:
            return fallback

        # Último recurso: si amount_mxn es 149, usar 86
        if abs(float(amount_mxn) - 149.0) < 0.05:
            return 86

        return preferred_offer_id if preferred_offer_id is not None else 86

    def create_order(
        self,
        customer_name: str,
        customer_email: str,
        customer_phone: str,
        offer_id: Optional[int] = None,
        amount_mxn: float = 149.0,
        sim_type: str = "esim",
        quantity: int = 1,
        landing_path: str = "/tienda/",
        source: str = "tienda-web",
        include_device: bool = False,
        wait_on_429: bool = True,
    ) -> Tuple[bool, Dict[str, Any]]:
        resolved_offer_id = self.resolve_offer_id(
            preferred_offer_id=offer_id,
            amount_mxn=amount_mxn,
            sim_type=sim_type,
        )

        payload = {
            "company_id": self.company_id,
            "landing_path": landing_path,
            "customer_name": customer_name,
            "customer_email": customer_email,
            "customer_phone": customer_phone,
            "sim_type": sim_type,
            "items": [
                {
                    "offer_id": resolved_offer_id,
                    "product_type": "plan",
                    "quantity": quantity,
                    "sim_type": sim_type,
                }
            ],
            "include_device": include_device,
            "source": source,
        }

        url = self._url(self.ORDERS_PATH)
        attempt = 0

        while True:
            attempt += 1
            try:
                resp = self.session.post(url, json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt <= self.max_retries:
                    time.sleep(self.retry_backoff_seconds * attempt)
                    continue
                return False, {
                    "status": False,
                    "http_status": None,
                    "attempts": attempt,
                    "message": f"Error de red en /orders: {exc}",
                    "errors": [],
                }

            data = self._parse_payload(resp)
            message = data.get("message", "") if isinstance(data, dict) else str(data)

            if resp.status_code in (200, 201) and (
                not isinstance(data, dict) or data.get("status", True) is not False
            ):
                result = data if isinstance(data, dict) else {"data": data}
                result.setdefault("http_status", resp.status_code)
                result["attempts"] = attempt
                result["resolved_offer_id"] = resolved_offer_id
                return True, result

            if resp.status_code == 404:
                return False, {
                    "status": False,
                    "http_status": 404,
                    "attempts": attempt,
                    "offer_id_tried": resolved_offer_id,
                    "message": message or f"Oferta {resolved_offer_id} no encontrada o no disponible",
                    "errors": data.get("errors", []) if isinstance(data, dict) else [],
                }

            if resp.status_code == 429:
                wait_sec = self._compute_rate_limit_wait(message, resp)
                if wait_on_429 and attempt <= self.max_retries:
                    time.sleep(wait_sec)
                    continue
                return False, {
                    "status": False,
                    "http_status": 429,
                    "attempts": attempt,
                    "waited_seconds": wait_sec,
                    "message": message or f"Rate limit (429). Espera {wait_sec}s.",
                    "errors": data.get("errors", []) if isinstance(data, dict) else [],
                }

            if resp.status_code >= 500 and attempt <= self.max_retries:
                time.sleep(self.retry_backoff_seconds * attempt)
                continue

            return False, {
                "status": False,
                "http_status": resp.status_code,
                "attempts": attempt,
                "message": message or f"HTTP {resp.status_code} en /orders",
                "errors": data.get("errors", []) if isinstance(data, dict) else [],
            }

    def init_stripe_payment(self, order_uuid: str) -> Tuple[bool, Dict[str, Any]]:
        resp = self.session.post(
            self._url(self.STRIPE_INIT_PATH),
            json={"order_uuid": order_uuid},
            timeout=self.timeout,
        )
        data = self._parse_payload(resp)
        if resp.ok and isinstance(data, dict):
            return True, data
        return False, {
            "status": False,
            "http_status": resp.status_code,
            "message": data.get("message", f"HTTP {resp.status_code} en stripe/init")
            if isinstance(data, dict)
            else str(data),
        }


def format_result_box(
    card: str,
    amount_mxn: int,
    gateway: str,
    sim_type: str,
    elapsed_sec: float,
    ok: bool,
    detail: Dict[str, Any],
) -> str:
    header = "✅ TRANSACCIÓN · ORDER CREATED" if ok else "🔴 TRANSACCIÓN · CHARGED FAILED"
    estado = "SUCCESS" if ok else "FAILED"
    attempts = int(detail.get("attempts", 1))
    http_code = detail.get("http_status", "N/A")
    msg = detail.get("message", "")
    errs = detail.get("errors", [])
    resp_str = f"HTTP {http_code} en /orders: {{'status': {ok}, 'message': '{msg}', 'errors': {errs}}}"

    return (
        f"{header}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"💳 Tarjeta: {card}\n"
        f"💰 Importe: ${amount_mxn} MXN\n"
        f"🏦 Banco: MASTERCARD 🇲🇽\n"
        f"🌐 Gateway: {gateway} ({sim_type.upper()} · {attempts} intento{'s' if attempts != 1 else ''})\n"
        f"⏰ Tiempo: {elapsed_sec:05.2f} s\n"
        f"📡 Estado: {estado}\n"
        f"📇 Respuesta: {resp_str}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"   🗯 G.T.A THE FATHERBOT 🗯"
    )


if __name__ == "__main__":
    client = PandaMovilClient(
        company_id=1,
        timeout=25.0,
        rate_limit_extra_seconds=15,
        min_rate_limit_wait=65,
        max_rate_limit_wait=180,
        max_retries=2,
        debug_catalog=False,
        # proxy="http://usuario:pass@geo.iproyal.com:12321",
    )

    card_sample = "5579209153222994|01|2030|178"
    start = time.perf_counter()

    ok, info = client.create_order(
        customer_name="Raul gallardo",
        customer_email="braulo099xxx@gmail.com",
        customer_phone="8113145888",
        offer_id=None,
        amount_mxn=149.0,
        sim_type="esim",
    )
    elapsed = time.perf_counter() - start

    print(
        format_result_box(
            card=card_sample,
            amount_mxn=149,
            gateway="PANDAMOVIL",
            sim_type="esim",
            elapsed_sec=elapsed,
            ok=ok,
            detail=info,
        )
    )

    if ok and info.get("order_uuid"):
        stripe_ok, stripe_data = client.init_stripe_payment(info["order_uuid"])
        print("Stripe init:", stripe_ok, json.dumps(stripe_data, ensure_ascii=False))

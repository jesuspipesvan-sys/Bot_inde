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

    def __init__(
        self,
        company_id: int = 1,
        timeout: float = 25.0,
        rate_limit_extra_seconds: int = 15,
        min_rate_limit_wait: int = 60,
        max_rate_limit_wait: int = 180,
        max_retries: int = 2,
        retry_backoff_seconds: float = 4.0,
        proxy: Optional[str] = None,
    ) -> None:
        self.company_id = company_id
        self.timeout = timeout
        self.rate_limit_extra_seconds = rate_limit_extra_seconds
        self.min_rate_limit_wait = min_rate_limit_wait
        self.max_rate_limit_wait = max_rate_limit_wait
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds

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
        self._cache_ttl: float = 300.0  # 5 minutos

    def _url(self, path: str) -> str:
        return f"{self.BASE_URL}{path}"

    @staticmethod
    def _parse_payload(resp: requests.Response) -> Any:
        try:
            return resp.json()
        except ValueError:
            return {"raw_text": resp.text}

    def _compute_rate_limit_wait(self, message: str, resp: requests.Response) -> int:
        # Busca números en mensajes como "Espera 53 segundos y vuelve a intentar."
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

    def get_catalog(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        now = time.time()
        if (
            not force_refresh
            and self._catalog_cache is not None
            and (now - self._catalog_ts) < self._cache_ttl
        ):
            return self._catalog_cache

        items: List[Dict[str, Any]] = []

        # 1) Catálogo por tipo (Movilidad / Panda)
        try:
            r1 = self.session.get(
                self._url(self.CATALOG_TYPE_PATH),
                params={"type": "Movilidad", "family_type": "Panda"},
                timeout=self.timeout,
            )
            if r1.ok:
                d1 = self._parse_payload(r1)
                if isinstance(d1, list):
                    for entry in d1:
                        if isinstance(entry, dict):
                            if "id" in entry:
                                items.append(entry)
                            for group_key in ("products", "plans", "offers", "items"):
                                if isinstance(entry.get(group_key), list):
                                    items.extend(entry[group_key])
                elif isinstance(d1, dict):
                    for group_key in ("products", "plans", "offers", "items", "data"):
                        if isinstance(d1.get(group_key), list):
                            items.extend(d1[group_key])
        except requests.RequestException:
            pass

        # 2) Planes públicos e-commerce
        try:
            r2 = self.session.get(
                self._url(self.CATALOG_PLANS_PATH),
                params={"company_id": self.company_id},
                timeout=self.timeout,
            )
            if r2.ok:
                d2 = self._parse_payload(r2)
                if isinstance(d2, list):
                    items.extend([x for x in d2 if isinstance(x, dict)])
                elif isinstance(d2, dict):
                    for group_key in ("plans", "offers", "products", "items", "data"):
                        if isinstance(d2.get(group_key), list):
                            items.extend(d2[group_key])
        except requests.RequestException:
            pass

        self._catalog_cache = items
        self._catalog_ts = now
        return items

    def resolve_offer_id(
        self,
        preferred_offer_id: Optional[int] = None,
        amount_mxn: float = 149.0,
        sim_type: str = "esim",
    ) -> Optional[int]:
        catalog = self.get_catalog()
        if not catalog:
            return preferred_offer_id

        available_ids = set()
        matched_by_amount: List[int] = []

        for item in catalog:
            raw_id = item.get("id") or item.get("offer_id")
            if raw_id is None:
                continue
            try:
                oid = int(raw_id)
            except (TypeError, ValueError):
                continue

            # Filtra explícitamente marcados como no disponibles si existe el campo
            if item.get("available") is False or item.get("is_active") is False:
                continue

            available_ids.add(oid)

            raw_price = (
                item.get("total_price")
                if item.get("total_price") is not None
                else item.get("amount", item.get("price"))
            )
            try:
                price = float(raw_price)
            except (TypeError, ValueError):
                continue

            if abs(price - float(amount_mxn)) < 0.01:
                # Si el item especifica sim_type / tipo, respétalo cuando aplique
                item_sim = str(item.get("sim_type") or "").lower()
                if not item_sim or sim_type.lower() in item_sim:
                    matched_by_amount.append(oid)

        if preferred_offer_id is not None and preferred_offer_id in available_ids:
            return preferred_offer_id

        if matched_by_amount:
            return matched_by_amount[0]

        return preferred_offer_id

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

        if resolved_offer_id is None:
            return False, {
                "status": False,
                "http_status": 404,
                "message": f"No se encontró offer_id disponible para importe ${amount_mxn} MXN",
                "errors": [],
            }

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
                    "message": f"Error de red en /orders: {exc}",
                    "errors": [],
                }

            data = self._parse_payload(resp)
            message = data.get("message", "") if isinstance(data, dict) else str(data)

            # Éxito
            if resp.status_code in (200, 201) and (
                not isinstance(data, dict) or data.get("status", True) is not False
            ):
                result = data if isinstance(data, dict) else {"data": data}
                result.setdefault("http_status", resp.status_code)
                result.setdefault("resolved_offer_id", resolved_offer_id)
                return True, result

            # 404: Oferta no encontrada / no disponible -> abortar de inmediato
            if resp.status_code == 404:
                return False, {
                    "status": False,
                    "http_status": 404,
                    "offer_id_tried": resolved_offer_id,
                    "message": message or f"Oferta {resolved_offer_id} no encontrada o no disponible",
                    "errors": data.get("errors", []) if isinstance(data, dict) else [],
                }

            # 429: Rate limit -> esperar tiempo ampliado y reintentar
            if resp.status_code == 429:
                wait_sec = self._compute_rate_limit_wait(message, resp)
                if wait_on_429 and attempt <= self.max_retries:
                    time.sleep(wait_sec)
                    continue
                return False, {
                    "status": False,
                    "http_status": 429,
                    "waited_seconds": wait_sec,
                    "message": message or f"Rate limit (429). Espera {wait_sec}s.",
                    "errors": data.get("errors", []) if isinstance(data, dict) else [],
                }

            # 5xx: Error temporal del servidor -> reintentar con backoff
            if resp.status_code >= 500 and attempt <= self.max_retries:
                time.sleep(self.retry_backoff_seconds * attempt)
                continue

            return False, {
                "status": False,
                "http_status": resp.status_code,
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
    attempts: int,
    elapsed_sec: float,
    ok: bool,
    detail: Dict[str, Any],
) -> str:
    header = "✅ TRANSACCIÓN · ORDER CREATED" if ok else "🔴 TRANSACCIÓN · CHARGED FAILED"
    estado = "SUCCESS" if ok else "FAILED"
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
        rate_limit_extra_seconds=15,  # Suma 15s extra sobre el tiempo indicado en el 429
        min_rate_limit_wait=65,       # Mínimo 65s de espera ante 429
        max_rate_limit_wait=180,
        max_retries=2,
        # proxy="http://usuario:pass@geo.iproyal.com:12321",  # Opcional
    )

    card_sample = "5579209153222994|01|2030|178"
    start = time.perf_counter()

    # Evita pasar offer_id=84 (no disponible); pasa None para resolver por monto=149
    # o especifica un offer_id válido del catálogo (ej. 86).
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
            attempts=1,
            elapsed_sec=elapsed,
            ok=ok,
            detail=info,
        )
    )

    if ok and info.get("order_uuid"):
        stripe_ok, stripe_data = client.init_stripe_payment(info["order_uuid"])
        print("Stripe init:", stripe_ok, json.dumps(stripe_data, ensure_ascii=False))

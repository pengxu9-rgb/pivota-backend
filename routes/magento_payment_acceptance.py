"""Read the connected merchant's network-program evidence for a named checkout method."""
from fastapi import APIRouter, Depends, HTTPException, Query

from routes.magento_integration import _authorize_merchant
from services.payment_orchestration.magento_acceptance import acceptance_matrix, active_store, preflight_enabled
from utils.auth import get_current_user

router = APIRouter(prefix="/integrations/magento", tags=["Magento Integration"])


@router.get("/{store_id}/payment-acceptance")
async def magento_payment_acceptance(
    store_id: str, store_view_code: str = Query(pattern=r"^[A-Za-z0-9_]{1,64}$"),
    market: str = Query(pattern=r"^[A-Z]{2}$"), currency: str = Query(pattern=r"^[A-Z]{3}$"),
    method: str = Query(pattern=r"^[A-Za-z0-9_-]{1,128}$"), current_user: dict = Depends(get_current_user),
):
    if not preflight_enabled():
        raise HTTPException(404, "Not found")
    store = await active_store(store_id)
    if not store:
        raise HTTPException(404, "Active Magento store not found")
    merchant_id, domain = store["merchant_id"], store["domain"]
    _authorize_merchant(current_user, merchant_id)
    rows = await acceptance_matrix(merchant_id=merchant_id, domain=domain, store_id=store_id,
                                   view=store_view_code, market=market, currency=currency, method=method)
    return {"store_id": store_id, "domain": domain, "store_view_code": store_view_code,
            "market": market, "currency": currency, "method": method, "acceptance": rows}

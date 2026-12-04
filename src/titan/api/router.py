from fastapi import APIRouter, Depends
from fastapi.routing import APIRoute

from titan.api import market, monitoring, shared_monitoring, short_term, strategies, system
from titan.api.deps import require_admin

public_router = APIRouter()
public_router.include_router(system.router)

protected_router = APIRouter(dependencies=[Depends(require_admin)])
protected_router.include_router(market.router)
protected_router.include_router(shared_monitoring.router)
protected_router.include_router(monitoring.router)
protected_router.include_router(short_term.router)
protected_router.include_router(strategies.router)
# Health remains public; protect the operational endpoints individually.
for route in system.router.routes:
    if isinstance(route, APIRoute) and route.path != "/health":
        route.dependencies.append(Depends(require_admin))

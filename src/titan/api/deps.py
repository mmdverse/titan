from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from titan.core.config import Settings
from titan.db.session import Database
from titan.exchange.toobit.client import ToobitPublicClient

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
bearer = HTTPBearer(auto_error=False)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_database(request: Request) -> Database:
    return request.app.state.database


def get_toobit(request: Request) -> ToobitPublicClient:
    return request.app.state.toobit


async def require_admin(
    request: Request,
    api_key: str | None = Security(api_key_header),
    credentials: HTTPAuthorizationCredentials | None = Security(bearer),
) -> None:
    settings: Settings = request.app.state.settings
    supplied = api_key or (credentials.credentials if credentials else None)
    if not supplied or supplied != settings.admin_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Valid X-API-Key or bearer token required",
            headers={"WWW-Authenticate": "Bearer"},
        )


AdminDependency = Depends(require_admin)

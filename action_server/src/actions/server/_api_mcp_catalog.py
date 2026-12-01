"""Authenticated read-only HTTP access to the active ordinary MCP catalog."""

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, StrictInt


class CatalogSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = ""
    package: str | None = None
    category: str | None = None
    limit: StrictInt = 20
    page_token: str | None = None


class CatalogDescribeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    names: list[str]
    revision: str


def create_mcp_catalog_router(
    helper: Callable[[], Any],
) -> APIRouter:
    router = APIRouter(prefix="/api/catalog/v1", tags=["MCP catalog"])

    @router.post("/search")
    def search(request: CatalogSearchRequest) -> dict[str, Any]:
        try:
            return (
                helper()
                ._catalog_projection()
                .search(
                    request.query,
                    package=request.package,
                    category=request.category,
                    limit=request.limit,
                    page_token=request.page_token,
                )
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post("/describe")
    def describe(request: CatalogDescribeRequest) -> dict[str, Any]:
        try:
            return (
                helper()
                ._catalog_projection()
                .describe(request.names, revision=request.revision)
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    return router

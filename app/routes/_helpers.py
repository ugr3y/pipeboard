"""Shared route helpers for resolving repositories and CI providers."""

from __future__ import annotations

from fastapi import HTTPException, Request, status

from app.database import Database
from app.models import ProviderType, Repository
from app.providers.base import CIProvider


async def resolve_repo_and_provider(
    request: Request,
    repo_identifier: str,
    *,
    require_in_db: bool = False,
) -> tuple[Repository, CIProvider, bool]:
    """Resolve a repo_key, full_name, or legacy bare slug to `(Repository, CIProvider, in_db)`.

    Raises HTTP 404 when the repository cannot be resolved, or HTTP 503 if the
    repository's provider is not currently enabled on this instance.
    """
    db: Database = request.app.state.db
    providers: dict[ProviderType, CIProvider] = request.app.state.providers

    repo = await db.get_repository(repo_identifier)
    if repo is not None:
        provider = providers.get(repo.provider)
        if provider is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Provider '{repo.provider.value}' is not enabled.",
            )
        return repo, provider, True

    if require_in_db:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository '{repo_identifier}' not found.",
        )

    if repo_identifier.startswith(f"{ProviderType.GITHUB.value}:"):
        rest = repo_identifier.split(":", 1)[1].strip("/")
        if "/" in rest and ProviderType.GITHUB in providers:
            owner, slug = rest.split("/", 1)
            if owner and slug:
                return (
                    Repository(
                        provider=ProviderType.GITHUB,
                        repo_key=repo_identifier,
                        owner=owner,
                        slug=slug,
                        name=slug,
                        full_name=rest,
                    ),
                    providers[ProviderType.GITHUB],
                    False,
                )

    elif repo_identifier.startswith(f"{ProviderType.BITBUCKET.value}:"):
        slug = repo_identifier.split(":", 1)[1].strip("/")
        if slug and ProviderType.BITBUCKET in providers:
            return (
                Repository(
                    provider=ProviderType.BITBUCKET,
                    repo_key=repo_identifier,
                    slug=slug,
                    name=slug,
                ),
                providers[ProviderType.BITBUCKET],
                False,
            )

    elif "/" in repo_identifier and ProviderType.GITHUB in providers:
        owner, slug = repo_identifier.strip("/").split("/", 1)
        if owner and slug:
            full_name = f"{owner}/{slug}"
            return (
                Repository(
                    provider=ProviderType.GITHUB,
                    owner=owner,
                    slug=slug,
                    name=slug,
                    full_name=full_name,
                ),
                providers[ProviderType.GITHUB],
                False,
            )

    elif ProviderType.BITBUCKET in providers and repo_identifier.strip():
        slug = repo_identifier.strip()
        return (
            Repository(
                provider=ProviderType.BITBUCKET,
                slug=slug,
                name=slug,
            ),
            providers[ProviderType.BITBUCKET],
            False,
        )

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Repository '{repo_identifier}' not found.",
    )

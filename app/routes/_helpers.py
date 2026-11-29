"""Shared route helpers for resolving repositories and CI providers."""

from __future__ import annotations

from fastapi import HTTPException, Request, status

from app.config import Settings
from app.database import AmbiguousRepositoryError, Database
from app.models import ProviderType, Repository, make_repo_key
from app.providers.base import CIProvider


def _is_valid_segment(segment: str) -> bool:
    return (
        bool(segment)
        and "/" not in segment
        and "\\" not in segment
        and segment not in {".", ".."}
    )


def _enforce_repo_scope(
    settings: Settings,
    provider_type: ProviderType,
    slug: str,
    *,
    owner: str = "",
    full_name: str = "",
) -> None:
    """Enforce configured owner and regex filters for cached and uncached repository requests."""
    if settings.is_repo_in_scope(provider_type, slug, owner=owner, full_name=full_name):
        return
    if (
        provider_type == ProviderType.GITHUB
        and settings.github_owner
        and owner.lower() != settings.github_owner.lower()
    ):
        detail = (
            f"Repository '{full_name or slug}' is outside configured GITHUB_OWNER "
            f"'{settings.github_owner}'."
        )
    elif provider_type == ProviderType.BITBUCKET and not owner:
        detail = "Repository workspace is unknown; sync before accessing it."
    elif (
        provider_type == ProviderType.BITBUCKET
        and owner.lower() != settings.bitbucket_workspace.lower()
    ):
        detail = f"Repository '{full_name or slug}' is outside configured BITBUCKET_WORKSPACE."
    else:
        detail = f"Repository '{full_name or slug}' is excluded by REPO_FILTER_REGEX."
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def resolve_repo_and_provider(
    request: Request,
    repo_identifier: str,
    *,
    require_in_db: bool = False,
) -> tuple[Repository, CIProvider, bool]:
    """Resolve a repo_key or unambiguous slug/full_name to `(Repository, CIProvider, in_db)`.

    Raises HTTP 409 when a bare identifier is ambiguous, HTTP 403 when a repository falls
    outside configured owner/regex scope, HTTP 404 when unresolved, or HTTP 503 if the
    repository's provider is not currently enabled on this instance.

    Uncached GitHub repositories are only served when GITHUB_OWNER is set. Without it the
    token may read any public repository, so only discovered (cached) repositories are served.
    """
    db: Database = request.app.state.db
    settings: Settings = request.app.state.settings
    providers: dict[ProviderType, CIProvider] = request.app.state.providers

    try:
        repo = await db.get_repository(repo_identifier, settings=settings)
    except AmbiguousRepositoryError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    if repo is not None:
        provider = providers.get(repo.provider)
        if provider is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Provider '{repo.provider.value}' is not enabled.",
            )
        owner = repo.owner.strip()
        if not owner and "/" in repo.full_name:
            owner = repo.full_name.split("/", 1)[0].strip()
        _enforce_repo_scope(
            settings,
            repo.provider,
            repo.slug,
            owner=owner,
            full_name=repo.full_name,
        )
        return repo, provider, True

    if require_in_db:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository '{repo_identifier}' not found.",
        )

    if repo_identifier.startswith(f"{ProviderType.GITHUB.value}:"):
        rest = repo_identifier.split(":", 1)[1].strip("/")
        parts = rest.split("/")
        if (
            len(parts) == 2
            and _is_valid_segment(parts[0])
            and _is_valid_segment(parts[1])
            and ProviderType.GITHUB in providers
            and settings.github_owner
        ):
            owner, slug = parts
            full_name = f"{owner}/{slug}"
            _enforce_repo_scope(
                settings,
                ProviderType.GITHUB,
                slug,
                owner=owner,
                full_name=full_name,
            )
            return (
                Repository(
                    provider=ProviderType.GITHUB,
                    repo_key=make_repo_key(ProviderType.GITHUB, slug, full_name),
                    owner=owner,
                    slug=slug,
                    name=slug,
                    full_name=full_name,
                ),
                providers[ProviderType.GITHUB],
                False,
            )

    elif repo_identifier.startswith(f"{ProviderType.BITBUCKET.value}:"):
        slug = repo_identifier.split(":", 1)[1].strip("/")
        if _is_valid_segment(slug) and ProviderType.BITBUCKET in providers:
            _enforce_repo_scope(
                settings, ProviderType.BITBUCKET, slug, owner=settings.bitbucket_workspace
            )
            return (
                Repository(
                    provider=ProviderType.BITBUCKET,
                    repo_key=make_repo_key(ProviderType.BITBUCKET, slug),
                    owner=settings.bitbucket_workspace,
                    slug=slug,
                    name=slug,
                ),
                providers[ProviderType.BITBUCKET],
                False,
            )

    elif "/" in repo_identifier and ProviderType.GITHUB in providers and settings.github_owner:
        parts = repo_identifier.strip("/").split("/")
        if len(parts) == 2 and _is_valid_segment(parts[0]) and _is_valid_segment(parts[1]):
            owner, slug = parts
            full_name = f"{owner}/{slug}"
            _enforce_repo_scope(
                settings,
                ProviderType.GITHUB,
                slug,
                owner=owner,
                full_name=full_name,
            )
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

    elif ProviderType.BITBUCKET in providers:
        slug = repo_identifier.strip()
        if _is_valid_segment(slug):
            _enforce_repo_scope(
                settings, ProviderType.BITBUCKET, slug, owner=settings.bitbucket_workspace
            )
            return (
                Repository(
                    provider=ProviderType.BITBUCKET,
                    owner=settings.bitbucket_workspace,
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

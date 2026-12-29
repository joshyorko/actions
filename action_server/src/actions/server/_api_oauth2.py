"""
We need to cover 2 use-cases here:

1. The Action Server UI.
    - In this case a cookie with a session id is created (both in the
      oauth urls as well as in the index)
    - A pop-up browser window is opened at `/oauth2/login`
    - The user provides his information
    - A `/actions/oauth2` request is received as a callback, at which
      point the session id will be connected to the token and a
      call to the action server should automatically add the required
      tokens when the action is called (and refresh them as needed).

2. VSCode
    - In this case the VSCode would start the action server
      and open `/oauth2/login` in a browser.
      -- When doing the login a `client_callback` must be passed so that the token
      can be retrieved later.
      -- The `reference_id` must also be passed so that the login state can be checked
      later on.
    - After the `/actions/oauth2` is triggered by the browser the `callback_url`
      will be triggered in succession.
"""

import datetime
import json
import logging
import typing
from functools import partial
from typing import Any, Callable, Coroutine, Iterable, Optional, Sequence

import requests
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute, APIRouter
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

if typing.TYPE_CHECKING:
    from requests_oauthlib import OAuth2Session  # type: ignore

    from actions.server._models import OAuth2UserData
    from actions.server.vendored_deps.oauth2_settings import (
        OAuth2ProviderSettingsResolved,
    )


class _ReconnectRequired(RuntimeError):
    def __init__(self):
        super().__init__("OAuth2 grant unavailable. Reconnect the provider.")


class _OAuthRoute(APIRoute):
    """Keep provider diagnostics and request values out of Runtime errors."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "Invalid OAuth2 parameters.") from None
            except _ReconnectRequired as exc:
                raise HTTPException(400, str(exc)) from None
            except Exception:
                raise HTTPException(
                    400, "OAuth2 request failed. Check settings or restart sign-in."
                ) from None

        return handle


oauth2_api_router = APIRouter(route_class=_OAuthRoute)

log = logging.getLogger(__name__)


class StatusResponseModel(BaseModel):
    success: bool
    error_message: Optional[str] = ""


def get_resolved_provider_settings(provider: str) -> "OAuth2ProviderSettingsResolved":
    import os

    from actions.server._settings import get_settings
    from actions.server.vendored_deps.oauth2_settings import (
        get_oauthlib2_provider_settings,
    )

    app_settings = get_settings()
    if not app_settings.use_https:
        os.environ[
            "OAUTHLIB_INSECURE_TRANSPORT"
        ] = "1"  # allow localhost `http` redirects

    oauth2_settings_file = app_settings.oauth2_settings

    if not oauth2_settings_file:
        raise RuntimeError(
            "Unable to make OAuth2 login because the oauth2 settings file is not set."
        )
    return get_oauthlib2_provider_settings(provider, oauth2_settings_file)


@oauth2_api_router.get("/oauth2/logout")
async def oauth2_logout(
    provider: str,
    request: Request,
    response: Response,
    reference_id: str = "",
) -> StatusResponseModel:
    from actions.server._encryption import decrypt_simple
    from actions.server._models import OAuth2UserData, get_db
    from actions.server._user_session import referenced_session_scope, session_scope

    use_session_scope: Any
    if reference_id:
        # Note: will only be able to access a user session created with:
        # create_user_session(external=True).
        use_session_scope = referenced_session_scope(reference_id)
    else:
        # The "provide_access_token" is only respected if reference_id
        # was given (in which case it was an external request and not an
        # automatically created session).
        use_session_scope = session_scope(request)

    db = get_db()

    with use_session_scope as session, db.connect():
        session.response = response
        where, values = db.where_from_dict(
            dict(user_session_id=session.session_id, provider=provider)
        )

        current_oauth2_user_data: list[OAuth2UserData] = db.all(
            OAuth2UserData, where=where, values=values
        )

        with db.transaction():
            db.delete_where(OAuth2UserData, where=where, values=values)

        if current_oauth2_user_data:
            settings = get_resolved_provider_settings(provider)
            revoke_url = settings.revocationEndpoint
            if revoke_url:
                for user_data in current_oauth2_user_data:
                    for token_attr in ["access_token", "refresh_token"]:
                        token = getattr(user_data, token_attr)
                        if not token:
                            continue
                        try:
                            token = typing.cast(str, decrypt_simple(token))
                        except Exception:
                            log.critical(
                                f"It was not possible to decrypt the {token_attr}, secrets won't be revoked in server."
                            )
                            continue
                        if not token:
                            continue

                        payload = {"token": token}
                        headers = {
                            "Content-Type": "application/x-www-form-urlencoded",
                            "Authorization": f"Bearer {token}",
                        }

                        p = requests.post(
                            revoke_url,
                            data=payload,
                            headers=headers,
                            timeout=30,
                            allow_redirects=False,
                        )

                        if p.status_code != 200:
                            log.critical(
                                "Failed to revoke token. Status code: %s", p.status_code
                            )

        response_model = StatusResponseModel(success=True)

    return response_model


@oauth2_api_router.get("/oauth2/login")
async def oauth2_login(
    provider: str,
    scopes: str,
    request: Request,
    reference_id: str = "",
    callback_url: str = "",
) -> RedirectResponse:
    """
    Args:
        provider: The provider (google, github, etc)
        scopes: A space-separated list of scopes requested.
        reference_id: If given the authentication info will later on be accessible through
            the given `reference_id`
    """

    if "," in scopes:
        log.info(
            "comma (,) found in scopes. Note that it's expected that a space separator is used."
        )
    from actions.server._user_session import ReferencedScopeContext, session_scope

    if callback_url:
        from ipaddress import ip_address
        from urllib.parse import urlsplit

        parsed = urlsplit(callback_url)
        host = parsed.hostname
        if (
            parsed.scheme not in ("http", "https")
            or not host
            or parsed.username is not None
            or (host != "localhost" and not ip_address(host).is_loopback)
        ):
            raise ValueError("Expected a loopback callback")

    if reference_id:
        ReferencedScopeContext(reference_id)

    with session_scope(request) as session:
        settings = get_resolved_provider_settings(provider)
        auth_url = settings.authorizationEndpoint

        oauth2_session = _create_oauth2_session(provider, scope=scopes.split(" "))

        params = settings.authParams or {}

        # The code_verifier is generated at this point
        authorization_url, state = oauth2_session.authorization_url(auth_url, **params)
        code_verifier = None
        if oauth2_session._pkce:
            # The code verifier is later needed to obtain tokens!
            code_verifier = oauth2_session._code_verifier
            assert (
                code_verifier
            ), "Expected _code_verifier to be set in the `authorization_url` method."

        session.set_session_data(
            f"oauth_state-${state}",
            {
                "provider": provider,
                "reference_id": reference_id,
                "callback_url": callback_url,
                "code_verifier": code_verifier,
            },
            expires_at=datetime.datetime.now() + datetime.timedelta(minutes=15),
        )

        response = RedirectResponse(url=authorization_url)
        session.response = response
        return response


class OAuth2StatusResponseForProvider(BaseModel):
    scopes: Optional[list[str]]
    expires_at: str  # iso-formatted datetime or empty string
    access_token: Optional[str]  # Only available if not an automatic id
    metadata: Optional[dict]  # Metadata which may be available


@oauth2_api_router.get("/oauth2/status")
async def oauth2_status(
    request: Request,
    response: "Response",
    reference_id: str = "",
    refresh_tokens: bool = False,
    force_refresh: bool = False,
    provide_access_token: bool = False,
) -> dict[str, OAuth2StatusResponseForProvider]:
    """
    Collects the current status for the OAuth2 (either for the
    current session or the passed `reference_id`).
    """
    import asyncio.futures

    from actions.server._encryption import decrypt_simple
    from actions.server._models import OAuth2UserData, get_db
    from actions.server._robo_utils.run_in_thread import run_in_thread_asyncio
    from actions.server._user_session import referenced_session_scope, session_scope

    use_session_scope: Any
    if reference_id:
        # Note: will only be able to access a user session created with:
        # create_user_session(external=True).
        use_session_scope = referenced_session_scope(reference_id)
    else:
        # The "provide_access_token" is only respected if reference_id
        # was given (in which case it was an external request and not an
        # automatically created session).
        use_session_scope = session_scope(request)
        provide_access_token = False

    provider_to_status: dict[str, OAuth2StatusResponseForProvider] = {}
    db = get_db()

    with use_session_scope as session, db.connect():
        session.response = response
        where, values = db.where_from_dict(dict(user_session_id=session.session_id))

        current_oauth2_user_data = db.all(OAuth2UserData, where=where, values=values)
        must_renew: list[OAuth2UserData] = []
        if refresh_tokens:
            if force_refresh:
                must_renew = [x for x in current_oauth2_user_data if _can_renew(x)]
            else:
                must_renew = [x for x in current_oauth2_user_data if _should_renew(x)]

        if must_renew:
            use_id = session.session_id
            # Renew in a thread.
            futures: list[asyncio.futures.Future[OAuth2UserData]] = [
                run_in_thread_asyncio(
                    partial(_refresh_token, use_id, x), name="oauth2-refresh"
                )
                for x in must_renew
            ]

            for f in futures:
                _new_oauth2_data = await f

            # Get the new results after it was renewed.
            current_oauth2_user_data = db.all(
                OAuth2UserData, where=where, values=values
            )

        for oauth2_user_data in current_oauth2_user_data:
            settings = get_resolved_provider_settings(oauth2_user_data.provider)
            access_token = None
            if provide_access_token and not _expired(oauth2_user_data):
                try:
                    access_token = typing.cast(
                        str, decrypt_simple(oauth2_user_data.access_token)
                    )
                except Exception:
                    log.critical(
                        "It was not possible to decrypt the access token, secrets won't be sent"
                        "(the storage key has probably changed, so, a new login will be needed)."
                    )
            metadata: dict = {}
            if settings.server:
                # Always pass the server if it's available.
                metadata["server"] = settings.server

            provider_to_status[
                oauth2_user_data.provider
            ] = OAuth2StatusResponseForProvider(
                expires_at=oauth2_user_data.expires_at,  # may be empty
                scopes=json.loads(oauth2_user_data.scopes)
                if oauth2_user_data.scopes
                else None,
                access_token=access_token,
                metadata=metadata,
            )

    return provider_to_status


def refresh_tokens(
    use_id: str, oauth2_user_data_lst: Iterable["OAuth2UserData"]
) -> list["OAuth2UserData"]:
    """
    Args:
        use_id: The id of the session to which the tokens are related to.
        oauth2_user_data_lst: The OAuth2 information that should have the
            access_token refreshed.
    """
    new_lst: list["OAuth2UserData"] = []

    for oauth2_user_data in oauth2_user_data_lst:
        assert oauth2_user_data.user_session_id == use_id

        if _should_renew(oauth2_user_data):
            oauth2_user_data = _refresh_token(use_id, oauth2_user_data)
        if _expired(oauth2_user_data):
            raise _ReconnectRequired()
        new_lst.append(oauth2_user_data)

    return new_lst


def _refresh_token(use_id: str, oauth2_user_data: "OAuth2UserData") -> "OAuth2UserData":
    """
    Refreshes the tokens from the input user data (in the given session).

    Updates the information in the database and returns a new OAuth2UserData
    instance with the updated values (the input instance will be unchanged).
    """
    from oauthlib.oauth2 import InvalidGrantError  # type: ignore

    from actions.server._models import get_db

    try:
        return _exchange_refresh_token(use_id, oauth2_user_data)
    except InvalidGrantError:
        # A rejected grant cannot be retried. Never remove a newer login.
        db = get_db()
        with db.connect(), db.transaction():
            db.delete(
                oauth2_user_data, ["user_session_id", "provider", "refresh_token"]
            )
        raise _ReconnectRequired() from None
    except _ReconnectRequired:
        raise
    except Exception:
        # This path also runs outside the router during action dispatch.
        raise RuntimeError(
            "OAuth2 refresh failed. Retry or reconnect the provider."
        ) from None


def _exchange_refresh_token(
    use_id: str, oauth2_user_data: "OAuth2UserData"
) -> "OAuth2UserData":
    from actions.server._encryption import decrypt_simple

    settings = get_resolved_provider_settings(oauth2_user_data.provider)
    code_verifier = oauth2_user_data.code_verifier
    if code_verifier:
        decrypted = decrypt_simple(code_verifier)
        assert isinstance(decrypted, str)
        code_verifier = decrypted

    oauth2_session = _create_oauth2_session(
        oauth2_user_data.provider, code_verifier=code_verifier
    )
    client_secret = settings.clientSecret
    client_id = settings.clientId
    token_url = settings.tokenEndpoint

    if not oauth2_user_data.refresh_token:
        raise RuntimeError(
            f"Unable to refresh token because a 'refresh_token' was not available. Provider: {oauth2_user_data.provider}."
        )

    try:
        refresh_token = decrypt_simple(oauth2_user_data.refresh_token)
    except Exception:
        raise RuntimeError(
            "It was not possible to decrypt the refresh_token "
            "(the storage key has probably changed, so, a new login will be needed)."
        )

    token = oauth2_session.refresh_token(
        token_url,
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        timeout=30,
    )

    return _update_db_with_token(
        use_id,
        oauth2_user_data.provider,
        token,
        code_verifier=code_verifier,
        previous=oauth2_user_data,
    )


def _can_renew(oauth2_user_data: "OAuth2UserData") -> bool:
    """
    Args:
        oauth2_user_data: The data to be checked

    Returns:
        True if the oauth2 access_token should be renewed and False otherwise.
    """
    from actions.server._encryption import decrypt_simple

    if not oauth2_user_data.refresh_token:
        # Unable to renew in this case as there's no refresh_token to renew.
        return False

    try:
        if not decrypt_simple(oauth2_user_data.refresh_token):
            return False
    except Exception:
        log.critical(
            f"It was not possible to decrypt the refresh_token from {oauth2_user_data.provider} "
            "(the storage key has probably changed, so, a new login will be needed)."
        )
        return False
    return True


def _expired(data: "OAuth2UserData", *, within_seconds: int = 0) -> bool:
    from actions.server._user_session import iso_to_datetime

    if not data.expires_at:
        return False
    try:
        expiry = iso_to_datetime(data.expires_at)
        now = datetime.datetime.now(expiry.tzinfo)
        return expiry.timestamp() <= now.timestamp() + within_seconds
    except (ValueError, OverflowError, OSError):
        raise _ReconnectRequired() from None


def _should_renew(oauth2_user_data: "OAuth2UserData") -> bool:
    return _expired(oauth2_user_data, within_seconds=600) and _can_renew(
        oauth2_user_data
    )


class CreatedReferenceId(BaseModel):
    reference_id: str


@oauth2_api_router.get("/oauth2/create-reference-id")
async def create_reference_id() -> CreatedReferenceId:
    """
    Creates a new reference ID (using this reference it's later possible
    to obtain the access_token and query the state of the OAuth2 authentication).
    """
    from actions.server._user_session import create_user_session

    response = CreatedReferenceId(reference_id=create_user_session(external=True).id)
    return response


def _create_oauth2_session(
    provider: str,
    state: Optional[str] = None,
    *,
    scope: Optional[Sequence[str]] = (),
    code_verifier: Optional[str] = None,
) -> "OAuth2Session":
    from requests_oauthlib import OAuth2Session  # type: ignore

    from actions.server._settings import get_settings

    settings = get_resolved_provider_settings(provider)

    client_id = settings.clientId
    app_settings = get_settings()
    base_url = app_settings.base_url
    assert base_url, "Internal error: `base_url` not available from app settings."
    redirect_uri = f"{base_url}/actions/oauth2/"

    kwargs: dict[str, Any] = {}

    if not settings.clientSecret:
        kwargs["pkce"] = "S256"

    if scope:
        kwargs["scope"] = scope

    oauth2_session = OAuth2Session(
        client_id=client_id, state=state, redirect_uri=redirect_uri, **kwargs
    )

    if oauth2_session._pkce and code_verifier:
        # If pkce without a code_verifier this may mean that the code verifier is still not generated.
        oauth2_session._code_verifier = code_verifier

    return oauth2_session


def _update_db_with_token(
    use_id: str,
    provider: str,
    token,
    *,
    code_verifier: str,
    previous: Optional["OAuth2UserData"] = None,
) -> "OAuth2UserData":
    from actions.server._database import Database
    from actions.server._encryption import encrypt_simple
    from actions.server._models import OAuth2UserData, get_db
    from actions.server._user_session import datetime_to_iso

    access_token = token.get("access_token", "")

    if not token.scope:  # It may not be available (Hubspot)
        scopes = previous.scopes if previous else ""
    else:
        if " " in token.scope:
            # This seems to be the correct in the RFC.
            scopes_lst = token.scope.split(" ")
        elif "," in token.scope:
            # Slack gives this.
            scopes_lst = token.scope.split(",")
        else:
            scopes_lst = [token.scope]
        scopes = json.dumps(scopes_lst)

    refresh_token = token.get("refresh_token") or ""
    if not refresh_token:
        log.info(
            f"No `refresh_token` provided when authenticating with provider: {provider} (a refresh will not be possible)."
        )
    expires_at = token.get("expires_at", "")
    if expires_at is not None and expires_at != "":
        expires_at = datetime_to_iso(expires_at)
    else:
        expires_at = ""
        log.info(
            f"No `expires_at` provided when authenticating with provider: {provider} (a refresh will not be possible)."
        )

        # TODO: Allow users to configure in config file if not available?
        # https://www.rfc-editor.org/rfc/rfc6749.html says:
        # expires_in: RECOMMENDED.
        # If omitted, the authorization server SHOULD provide the
        # expiration time via other means or document the default value

    token_type = token.get("token_type", previous.token_type if previous else "")

    data = OAuth2UserData(
        user_session_id=use_id,
        provider=provider,
        refresh_token=encrypt_simple(refresh_token) if refresh_token else refresh_token,
        access_token=encrypt_simple(access_token) if access_token else access_token,
        expires_at=expires_at,
        token_type=token_type,
        scopes=scopes,
        code_verifier=encrypt_simple(code_verifier) if code_verifier else code_verifier,
    )

    db: Database = get_db()
    with db.connect(), db.transaction():
        if previous is not None:
            # A logout or a newer grant may have won while the provider replied.
            where, values = db.where(
                previous, ["user_session_id", "provider", "refresh_token"]
            )
            if not db.all(OAuth2UserData, where=where, values=values):
                raise _ReconnectRequired()
        db.insert_or_update(data, ["user_session_id", "provider"])

    return data


@oauth2_api_router.get("/actions/oauth2/", include_in_schema=False)
@oauth2_api_router.get("/actions/oauth2")
async def oauth2_redirect(request: Request, state: str = "") -> HTMLResponse:
    """
    Callback that should've been registered in the OAuth2 callback to
    complete the authentication flow.
    """

    from actions.server._user_session import session_scope

    with session_scope(request) as session:
        oauth_state = session.get_session_data(f"oauth_state-${state}", drop=True)
        if not oauth_state:
            raise RuntimeError(
                "Internal error: session data invalid to make OAuth2 authentication."
            )

        if not isinstance(oauth_state, dict):
            raise RuntimeError(
                "Internal error: saved session data is invalid to make OAuth2 authentication."
            )

        provider = typing.cast(str, oauth_state["provider"])
        reference_id = typing.cast(str, oauth_state["reference_id"])
        callback_url = typing.cast(str, oauth_state["callback_url"])
        code_verifier = typing.cast(str, oauth_state["code_verifier"] or "")

        assert isinstance(provider, str)
        assert isinstance(callback_url, str)
        if code_verifier:
            assert isinstance(code_verifier, str)

        settings = get_resolved_provider_settings(provider)
        client_secret = settings.clientSecret
        token_url = settings.tokenEndpoint

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        }

        if settings.additionalHeaders:
            headers.update(settings.additionalHeaders)

        oauth2_session = _create_oauth2_session(
            provider, state, code_verifier=code_verifier
        )

        token = oauth2_session.fetch_token(
            token_url,
            client_secret=client_secret,
            authorization_response=str(request.url),
            headers=headers,
            include_client_id=True,
            timeout=30,
        )

        use_id = reference_id
        if not use_id:
            use_id = session.session_id

        data = _update_db_with_token(
            use_id, provider, token, code_verifier=code_verifier
        )

        if reference_id and callback_url:
            result = requests.post(
                callback_url,
                allow_redirects=False,
                timeout=10,
                json={
                    "provider": provider,
                    "reference_id": reference_id,
                    "access_token": token.get("access_token", ""),
                    "expires_at": data.expires_at,
                    "token_type": data.token_type,
                    "scopes": data.scopes,
                },
            )
            if not 200 <= result.status_code < 300:
                raise RuntimeError("Local OAuth2 notification failed")

        response = HTMLResponse(
            """
<html>
<body>

    <h3>OAuth2 authentication flow completed!</h3><br/><br/>
    <p>This window may now be closed.</p>
    <script>
        if (window.opener && typeof window.opener.finishOAuth2 === "function") {
            window.opener.finishOAuth2();
        }
    </script>
</body>
</html>
"""
        )
        session.response = response

    return response

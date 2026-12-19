"""MCP OAuth 2.1 authorization server: dynamic client registration, PKCE codes and rotating refresh tokens.

Clients such as ChatGPT connectors cannot send a personal access token, so they obtain
short-lived `et_oat_` access tokens instead. Tokens carry the same read/write scopes as PATs
and resolve to the same identity shape, so MCP tools need no changes. Only SHA-256 hashes
of codes, secrets and tokens are stored.
"""
import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from app.core import settings
from app.exceptions import NotFoundError
from app.models import OAuthClient, OAuthGrant, OAuthAuthorizationCode, OAuthAccessToken, User
from app.services.base import BaseService

SCOPES = ('read', 'write')
ACCESS_PREFIX = 'et_oat_'
REFRESH_PREFIX = 'et_ort_'
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=90)
CODE_TTL = timedelta(minutes=5)
AUTH_METHODS = ('none', 'client_secret_post', 'client_secret_basic')


class OAuthError(Exception):
    """An RFC 6749 error: `error` is the protocol code, `description` is safe to show the client."""

    def __init__(self, error, description, status_code=400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status_code = status_code


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def now():
    return datetime.now(timezone.utc)


def aware(value):
    # SQLite returns naive datetimes even for timezone-aware columns; all stored values are UTC.
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def mcp_resource():
    return settings.api_base_url + '/mcp'


def resource_metadata_url():
    return settings.api_base_url + '/.well-known/oauth-protected-resource'


def bearer_challenge(error=None):
    challenge = f'Bearer resource_metadata="{resource_metadata_url()}"'
    if error:
        challenge += f', error="{error}"'
    return challenge


def parse_scopes(scope):
    """Unknown scopes are ignored and an empty request means everything, so generic clients still connect.
    The consent page lets the user narrow the result before anything is issued."""
    requested = [item for item in (scope or '').split() if item in SCOPES]
    return sorted(set(requested)) or list(SCOPES)


def valid_redirect_uri(uri):
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    parts = urlsplit(uri)
    if parts.fragment or not parts.netloc or parts.username or parts.password:
        return False
    if parts.scheme == 'https':
        return True
    return parts.scheme == 'http' and parts.hostname in ('localhost', '127.0.0.1', '::1')


def same_resource(resource):
    return resource.rstrip('/') == mcp_resource() or resource.rstrip('/') == settings.api_base_url


class OAuthService(BaseService):
    def register_client(self, metadata):
        if not isinstance(metadata, dict):
            raise OAuthError('invalid_client_metadata', 'Registration body must be a JSON object')
        uris = metadata.get('redirect_uris')
        if not isinstance(uris, list) or not 1 <= len(uris) <= 10 or not all(valid_redirect_uri(u) for u in uris):
            raise OAuthError('invalid_redirect_uri',
                             'Provide 1-10 redirect_uris using https (or http on localhost) without fragments')
        method = metadata.get('token_endpoint_auth_method') or 'client_secret_basic'  # RFC 7591 default
        if method not in AUTH_METHODS:
            raise OAuthError('invalid_client_metadata', f'token_endpoint_auth_method must be one of {", ".join(AUTH_METHODS)}')
        grant_types = metadata.get('grant_types') or ['authorization_code', 'refresh_token']
        if 'authorization_code' not in grant_types or not set(grant_types) <= {'authorization_code', 'refresh_token'}:
            raise OAuthError('invalid_client_metadata', 'Only authorization_code and refresh_token grants are supported')
        response_types = metadata.get('response_types') or ['code']
        if response_types != ['code']:
            raise OAuthError('invalid_client_metadata', 'Only the code response type is supported')
        name = metadata.get('client_name')
        name = name.strip()[:200] if isinstance(name, str) and name.strip() else None
        secret = None if method == 'none' else 'et_ocs_' + secrets.token_urlsafe(32)
        client = OAuthClient(id='et_oci_' + secrets.token_urlsafe(16), client_name=name,
                             client_secret_hash=digest(secret) if secret else None,
                             token_endpoint_auth_method=method, redirect_uris=list(dict.fromkeys(uris)))
        self.db.add(client)
        self.commit()
        response = {
            'client_id': client.id, 'client_id_issued_at': int(now().timestamp()),
            'client_name': name, 'redirect_uris': client.redirect_uris,
            'token_endpoint_auth_method': method, 'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'], 'scope': ' '.join(SCOPES),
        }
        if secret:
            response.update(client_secret=secret, client_secret_expires_at=0)
        return response

    def get_client(self, client_id):
        return self.db.get(OAuthClient, client_id) if isinstance(client_id, str) and client_id else None

    def validate_client_redirect(self, client_id, redirect_uri):
        """Errors here must be shown to the user, never redirected: the redirect target is untrusted."""
        client = self.get_client(client_id)
        if client is None:
            raise OAuthError('invalid_client', 'Unknown client. Remove and re-add the connector.')
        if redirect_uri not in client.redirect_uris:
            raise OAuthError('invalid_request', 'redirect_uri is not registered for this client')
        return client

    def validate_authorization_params(self, params):
        if params.get('response_type') != 'code':
            raise OAuthError('unsupported_response_type', 'Only response_type=code is supported')
        challenge = params.get('code_challenge') or ''
        if not 43 <= len(challenge) <= 128:
            raise OAuthError('invalid_request', 'A PKCE code_challenge is required')
        if params.get('code_challenge_method') != 'S256':
            raise OAuthError('invalid_request', 'code_challenge_method must be S256')
        resource = params.get('resource')
        if resource and not same_resource(resource):
            raise OAuthError('invalid_target', 'Unknown resource')
        return parse_scopes(params.get('scope'))

    def create_code(self, client_id, user_id, redirect_uri, code_challenge, scopes):
        code = secrets.token_urlsafe(32)
        self.db.add(OAuthAuthorizationCode(
            code_hash=digest(code), client_id=client_id, user_id=user_id, redirect_uri=redirect_uri,
            code_challenge=code_challenge, scopes=sorted(set(scopes)), expires_at=now() + CODE_TTL))
        self.commit()
        return code

    def authenticate_client(self, client_id, client_secret):
        client = self.get_client(client_id)
        if client is None:
            raise OAuthError('invalid_client', 'Unknown client', 401)
        if client.client_secret_hash:
            if not client_secret or not hmac.compare_digest(digest(client_secret), client.client_secret_hash):
                raise OAuthError('invalid_client', 'Client authentication failed', 401)
        return client

    def exchange_code(self, client, code, redirect_uri, code_verifier):
        row = self.db.get(OAuthAuthorizationCode, digest(code)) if code else None
        if row is None or row.client_id != client.id:
            raise OAuthError('invalid_grant', 'Invalid authorization code')
        if row.used_at is not None:
            # Replay suggests the code leaked; revoke whatever it already produced.
            if row.grant_id:
                grant = self.db.get(OAuthGrant, row.grant_id)
                if grant and grant.revoked_at is None:
                    grant.revoked_at = now()
                    self.commit()
            raise OAuthError('invalid_grant', 'Authorization code already used')
        if aware(row.expires_at) < now():
            raise OAuthError('invalid_grant', 'Authorization code expired')
        if redirect_uri != row.redirect_uri:
            raise OAuthError('invalid_grant', 'redirect_uri does not match the authorization request')
        if not code_verifier or not 43 <= len(code_verifier) <= 128:
            raise OAuthError('invalid_grant', 'A valid code_verifier is required')
        expected = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).rstrip(b'=').decode()
        if not hmac.compare_digest(expected, row.code_challenge):
            raise OAuthError('invalid_grant', 'PKCE verification failed')
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        grant = OAuthGrant(user_id=row.user_id, client_id=client.id, scopes=row.scopes,
                           refresh_token_hash=digest(refresh), refresh_expires_at=now() + REFRESH_TTL)
        self.db.add(grant)
        self.db.flush()
        row.used_at = now()
        row.grant_id = grant.id
        return self._issue(grant, refresh)

    def refresh(self, client, refresh_token):
        grant = None
        if refresh_token and refresh_token.startswith(REFRESH_PREFIX):
            grant = self.db.query(OAuthGrant).filter(OAuthGrant.refresh_token_hash == digest(refresh_token)).first()
        if (grant is None or grant.client_id != client.id or grant.revoked_at is not None
                or aware(grant.refresh_expires_at) < now()):
            raise OAuthError('invalid_grant', 'Invalid or expired refresh token')
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        grant.refresh_token_hash = digest(refresh)
        grant.refresh_expires_at = now() + REFRESH_TTL
        return self._issue(grant, refresh)

    def _issue(self, grant, refresh):
        # Earlier access tokens stay valid until expiry so in-flight requests survive a refresh.
        self.db.query(OAuthAccessToken).filter(
            OAuthAccessToken.grant_id == grant.id, OAuthAccessToken.expires_at < now()).delete()
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        self.db.add(OAuthAccessToken(token_hash=digest(access), grant_id=grant.id, expires_at=now() + ACCESS_TTL))
        self.commit()
        return {'access_token': access, 'token_type': 'Bearer', 'expires_in': int(ACCESS_TTL.total_seconds()),
                'refresh_token': refresh, 'scope': ' '.join(grant.scopes)}

    def authenticate_access_token(self, plaintext):
        """Return a PAT-compatible identity, or None for any invalid, expired or revoked token."""
        token = self.db.get(OAuthAccessToken, digest(plaintext))
        if token is None or aware(token.expires_at) < now():
            return None
        grant = self.db.get(OAuthGrant, token.grant_id)
        if grant is None or grant.revoked_at is not None:
            return None
        user = self.db.get(User, grant.user_id)
        if user is None:
            return None
        grant.last_used_at = now()
        identity = {'user_id': user.id, 'email': user.email, 'name': user.name,
                    'provider': user.provider.value, 'token_id': 'oauth:' + grant.id,
                    'scopes': tuple(grant.scopes)}
        self.commit()
        return identity

    def revoke_token(self, client, token):
        """RFC 7009: revoke the grant behind a refresh or access token; unknown tokens are not an error."""
        grant = None
        if token and token.startswith(REFRESH_PREFIX):
            grant = self.db.query(OAuthGrant).filter(OAuthGrant.refresh_token_hash == digest(token)).first()
        elif token and token.startswith(ACCESS_PREFIX):
            access = self.db.get(OAuthAccessToken, digest(token))
            grant = self.db.get(OAuthGrant, access.grant_id) if access else None
        if grant and grant.client_id == client.id and grant.revoked_at is None:
            grant.revoked_at = now()
            self.commit()

    def list_grants(self, user_id):
        rows = (self.db.query(OAuthGrant, OAuthClient)
                .join(OAuthClient, OAuthClient.id == OAuthGrant.client_id)
                .filter(OAuthGrant.user_id == user_id, OAuthGrant.revoked_at.is_(None))
                .order_by(OAuthGrant.created_at.desc(), OAuthGrant.id).all())
        return [{'id': grant.id, 'client_name': client.client_name or 'Unnamed client',
                 'redirect_host': urlsplit(client.redirect_uris[0]).hostname, 'scopes': grant.scopes,
                 'created_at': grant.created_at, 'last_used_at': grant.last_used_at}
                for grant, client in rows]

    def revoke_grant(self, user_id, grant_id):
        grant = self.db.query(OAuthGrant).filter(OAuthGrant.id == grant_id, OAuthGrant.user_id == user_id).first()
        if grant is None:
            raise NotFoundError('Connected app', grant_id)
        if grant.revoked_at is None:
            grant.revoked_at = now()
            self.commit()

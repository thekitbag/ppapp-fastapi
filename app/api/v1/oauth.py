"""MCP OAuth endpoints for clients that cannot use personal access tokens (e.g. ChatGPT connectors).

Discovery and protocol endpoints live at the API root because RFC 8414/9728 fix the
`/.well-known/` paths. Consent reuses the existing Google/Microsoft browser session.
"""
import base64
import html
from datetime import datetime, timedelta
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit, parse_qsl

import jwt
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.v1.auth import get_auth_service, get_current_user_dep
from app.api.v1.tokens import check_origin
from app.core import settings, get_logger
from app.db import get_db
from app.models import User
from app.services.oauth import (OAuthError, OAuthService, SCOPES, AUTH_METHODS, mcp_resource, now)

logger = get_logger(__name__)
router = APIRouter(tags=["oauth"])
grants_router = APIRouter()

CONSENT_AUDIENCE = 'eigentask-oauth-consent'
CONSENT_TTL = timedelta(minutes=10)
NO_STORE = {'Cache-Control': 'no-store', 'Pragma': 'no-cache'}
PAGE_HEADERS = {**NO_STORE, 'X-Frame-Options': 'DENY', # same-origin, not no-referrer: no-referrer makes the consent POST send `Origin: null`.
                'Referrer-Policy': 'same-origin',
                # No form-action: browsers apply it to the post-consent redirect to the client.
                'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"}


# --- discovery -------------------------------------------------------------------------------

def protected_resource_metadata():
    return {'resource': mcp_resource(), 'authorization_servers': [settings.api_base_url],
            'scopes_supported': list(SCOPES), 'bearer_methods_supported': ['header'],
            'resource_name': 'Eigentask'}


@router.get('/.well-known/oauth-protected-resource', include_in_schema=False)
@router.get('/.well-known/oauth-protected-resource/mcp', include_in_schema=False)
def oauth_protected_resource():
    return protected_resource_metadata()


@router.get('/.well-known/oauth-authorization-server', include_in_schema=False)
@router.get('/.well-known/oauth-authorization-server/mcp', include_in_schema=False)
def oauth_authorization_server():
    base = settings.api_base_url
    return {
        'issuer': base,
        'authorization_endpoint': base + '/oauth/authorize',
        'token_endpoint': base + '/oauth/token',
        'registration_endpoint': base + '/oauth/register',
        'revocation_endpoint': base + '/oauth/revoke',
        'scopes_supported': list(SCOPES),
        'response_types_supported': ['code'],
        'grant_types_supported': ['authorization_code', 'refresh_token'],
        'code_challenge_methods_supported': ['S256'],
        'token_endpoint_auth_methods_supported': list(AUTH_METHODS),
        'revocation_endpoint_auth_methods_supported': list(AUTH_METHODS),
    }


# --- protocol --------------------------------------------------------------------------------

def oauth_error_response(exc: OAuthError):
    headers = dict(NO_STORE)
    if exc.status_code == 401:
        headers['WWW-Authenticate'] = 'Basic realm="eigentask"'
    return JSONResponse({'error': exc.error, 'error_description': exc.description},
                        status_code=exc.status_code, headers=headers)


@router.post('/oauth/register', include_in_schema=False)
async def register(request: Request, db: Session = Depends(get_db)):
    try:
        metadata = await request.json()
    except ValueError:
        metadata = None
    try:
        client = OAuthService(db).register_client(metadata)
    except OAuthError as exc:
        return oauth_error_response(exc)
    logger.info('Registered OAuth client %s', client['client_id'])
    return JSONResponse(client, status_code=201, headers=NO_STORE)


async def client_credentials(request: Request):
    form = dict(await request.form())
    client_id, client_secret = form.get('client_id'), form.get('client_secret')
    scheme, _, encoded = request.headers.get('authorization', '').partition(' ')
    if scheme.lower() == 'basic' and encoded:
        try:
            decoded = base64.b64decode(encoded).decode()
        except ValueError:
            raise OAuthError('invalid_client', 'Malformed Basic credentials', 401)
        basic_id, _, basic_secret = decoded.partition(':')
        client_id, client_secret = unquote(basic_id), unquote(basic_secret)
    return form, client_id, client_secret


@router.post('/oauth/token', include_in_schema=False)
async def token(request: Request, db: Session = Depends(get_db)):
    try:
        form, client_id, client_secret = await client_credentials(request)
        service = OAuthService(db)
        client = service.authenticate_client(client_id, client_secret)
        grant_type = form.get('grant_type')
        if grant_type == 'authorization_code':
            if form.get('resource') and form['resource'].rstrip('/') not in (mcp_resource(), settings.api_base_url):
                raise OAuthError('invalid_target', 'Unknown resource')
            body = service.exchange_code(client, form.get('code'), form.get('redirect_uri'), form.get('code_verifier'))
        elif grant_type == 'refresh_token':
            body = service.refresh(client, form.get('refresh_token'))
        else:
            raise OAuthError('unsupported_grant_type', 'Use authorization_code or refresh_token')
    except OAuthError as exc:
        return oauth_error_response(exc)
    return JSONResponse(body, headers=NO_STORE)


@router.post('/oauth/revoke', include_in_schema=False)
async def revoke(request: Request, db: Session = Depends(get_db)):
    try:
        form, client_id, client_secret = await client_credentials(request)
        service = OAuthService(db)
        service.revoke_token(service.authenticate_client(client_id, client_secret), form.get('token'))
    except OAuthError as exc:
        return oauth_error_response(exc)
    return Response(status_code=200, headers=NO_STORE)


# --- authorization and consent ---------------------------------------------------------------

def page(title, body, status_code=200):
    return HTMLResponse(f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · Eigentask</title>
<style>
:root {{ color-scheme: light dark; --ink:#111; --paper:#fff; --accent:#ffd400; }}
@media (prefers-color-scheme: dark) {{ :root {{ --ink:#f5f5f5; --paper:#161616; --accent:#e6c000; }} }}
body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:var(--paper); color:var(--ink);
       font:16px/1.5 system-ui, -apple-system, Segoe UI, sans-serif; }}
main {{ box-sizing:border-box; width:min(440px, calc(100vw - 32px)); border:3px solid var(--ink);
       box-shadow:6px 6px 0 var(--ink); padding:24px; margin:16px; }}
h1 {{ font-size:1.4rem; margin:0 0 12px; }}
p, li {{ margin:8px 0; }} code {{ word-break:break-all; }}
.actions {{ display:flex; gap:12px; margin-top:20px; flex-wrap:wrap; }}
button, a.button {{ font:inherit; font-weight:700; padding:10px 16px; border:3px solid var(--ink); cursor:pointer;
       background:var(--paper); color:var(--ink); text-decoration:none; box-shadow:3px 3px 0 var(--ink); }}
button.primary, a.button {{ background:var(--accent); color:#111; }}
label {{ display:flex; gap:8px; align-items:flex-start; margin:8px 0; }}
.muted {{ opacity:.75; font-size:.9rem; }}
</style></head><body><main>{body}</main></body></html>''', status_code=status_code, headers=PAGE_HEADERS)


def error_page(message, status_code=400):
    return page('Cannot connect', f'<h1>Cannot connect</h1><p>{html.escape(message)}</p>', status_code)


def redirect_with(uri, **params):
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(key, value) for key, value in params.items() if value is not None]
    return urlunsplit(parts._replace(query=urlencode(query)))


def session_user(request: Request, db: Session):
    cookie = request.cookies.get(settings.session_cookie_name)
    data = get_auth_service().verify_session_token(cookie) if cookie else None
    user_id = (data or {}).get('user_id')
    return db.get(User, user_id) if user_id else None


def login_page(request: Request, client_name):
    return_to = quote(request.url.path + '?' + request.url.query, safe='')
    auth = get_auth_service()
    links = []
    if auth.google_configured:
        links.append(f'<a class="button" href="/auth/google/login?return_to={return_to}">Sign in with Google</a>')
    if auth.ms_configured:
        links.append(f'<a class="button" href="/auth/ms/login?return_to={return_to}">Sign in with Microsoft</a>')
    if not links:
        links.append('<p class="muted">No sign-in provider is configured on this server.</p>')
    return page('Sign in', f'''<h1>Sign in to Eigentask</h1>
<p><strong>{html.escape(client_name)}</strong> wants to connect to your Eigentask account.
Sign in first, then you can review what it may access.</p>
<div class="actions">{''.join(links)}</div>''')


@router.get('/oauth/authorize', include_in_schema=False)
def authorize(request: Request, db: Session = Depends(get_db)):
    params = dict(request.query_params)
    service = OAuthService(db)
    try:
        client = service.validate_client_redirect(params.get('client_id'), params.get('redirect_uri'))
    except OAuthError as exc:
        return error_page(exc.description)
    redirect_uri, state = params['redirect_uri'], params.get('state')
    try:
        scopes = service.validate_authorization_params(params)
    except OAuthError as exc:
        return RedirectResponse(redirect_with(redirect_uri, error=exc.error, error_description=exc.description,
                                              state=state, iss=settings.api_base_url), status_code=302)
    if not settings.jwt_secret:
        return error_page('Sign-in is not configured on this server.', 503)
    client_name = client.client_name or 'An unnamed application'
    user = session_user(request, db)
    if user is None:
        return login_page(request, client_name)
    consent = jwt.encode({
        'aud': CONSENT_AUDIENCE, 'exp': now() + CONSENT_TTL, 'uid': user.id, 'client_id': client.id,
        'redirect_uri': redirect_uri, 'code_challenge': params['code_challenge'], 'scopes': scopes, 'state': state,
    }, settings.jwt_secret, algorithm='HS256')
    host = urlsplit(redirect_uri).hostname
    write = ''
    if 'write' in scopes:
        write = '''<label><input type="checkbox" name="allow_write" value="1" checked>
<span><strong>Create and update</strong> goals and tasks (no deletes)</span></label>'''
    return page('Connect app', f'''<h1>Connect {html.escape(client_name)}?</h1>
<p>Signed in as <strong>{html.escape(user.email)}</strong>.</p>
<p>After you approve, you return to <code>{html.escape(host)}</code>. Only continue if you started this connection.</p>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="consent" value="{html.escape(consent)}">
<label><input type="checkbox" checked disabled><span><strong>Read</strong> your goals, tasks, tags and insights</span></label>
{write}
<div class="actions"><button class="primary" type="submit" name="decision" value="approve">Approve</button>
<button type="submit" name="decision" value="deny">Deny</button></div>
</form>
<p class="muted">You can disconnect it at any time from Eigentask settings.</p>''')


@router.post('/oauth/authorize', include_in_schema=False)
async def authorize_decision(request: Request, db: Session = Depends(get_db)):
    origin = request.headers.get('origin')
    if origin and origin != settings.api_base_url:
        return error_page('This request came from an untrusted page.', 403)
    form = await request.form()
    try:
        consent = jwt.decode(form.get('consent') or '', settings.jwt_secret or '', algorithms=['HS256'],
                             audience=CONSENT_AUDIENCE)
    except jwt.PyJWTError:
        return error_page('This approval page expired. Start connecting again from the app.')
    user = session_user(request, db)
    if user is None or user.id != consent['uid']:
        return error_page('You are no longer signed in as the account that started this connection.', 403)
    service = OAuthService(db)
    try:
        service.validate_client_redirect(consent['client_id'], consent['redirect_uri'])
    except OAuthError as exc:
        return error_page(exc.description)
    target = consent['redirect_uri']
    if form.get('decision') != 'approve':
        return RedirectResponse(redirect_with(target, error='access_denied', state=consent['state'],
                                              iss=settings.api_base_url), status_code=303)
    scopes = [scope for scope in consent['scopes'] if scope == 'read' or form.get('allow_write') == '1']
    if 'read' not in scopes:
        scopes.append('read')
    code = service.create_code(consent['client_id'], user.id, target, consent['code_challenge'], scopes)
    logger.info('OAuth consent approved client=%s user_id=%s scopes=%s', consent['client_id'], user.id, scopes)
    return RedirectResponse(redirect_with(target, code=code, state=consent['state'], iss=settings.api_base_url),
                            status_code=303)


# --- connected apps (cookie-authenticated web settings) --------------------------------------

class GrantOut(BaseModel):
    id: str
    client_name: str
    redirect_host: str | None
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None


@grants_router.get('/grants', response_model=list[GrantOut])
def list_grants(response: Response, user=Depends(get_current_user_dep), db: Session = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    return OAuthService(db).list_grants(user['user_id'])


@grants_router.delete('/grants/{grant_id}', status_code=204, dependencies=[Depends(check_origin)])
def revoke_grant(grant_id: str, user=Depends(get_current_user_dep), db: Session = Depends(get_db)):
    OAuthService(db).revoke_grant(user['user_id'], grant_id)

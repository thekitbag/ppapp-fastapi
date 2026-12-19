"""MCP OAuth: discovery, dynamic registration, consent, PKCE, refresh rotation, revocation and MCP access."""
import asyncio
import base64
import hashlib
import re
import secrets
from datetime import timedelta
from html import unescape
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.auth import get_current_user_dep, safe_return_to
from app.core import settings
from app.db import Base, get_db
from app.main import create_app
from app.models import User, ProviderEnum, Goal, OAuthAccessToken, OAuthGrant
from app.services.oauth import digest, now
from app.services.tokens import TokenService

REDIRECT = 'https://chatgpt.com/connector_platform_oauth_redirect'
SECRET = 'test-secret-with-at-least-32-bytes'


@pytest.fixture
def env(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        for uid in ['a', 'b']:
            db.add(User(id=uid, provider=ProviderEnum.google, provider_sub=uid, email=uid + '@example.com'))
            db.add(Goal(id=uid + 'annual', user_id=uid, title=uid + ' annual', type='annual', plan_ref='A1'))
        db.commit()
    monkeypatch.setattr(settings, 'jwt_secret', SECRET)
    monkeypatch.setattr(settings, 'api_base_url', 'http://localhost:8000')
    app = create_app()

    def provide_db():
        with sessions() as session:
            yield session
    app.dependency_overrides[get_db] = provide_db
    app.dependency_overrides.pop(get_current_user_dep, None)  # use real cookie auth
    yield app, sessions
    engine.dispose()


def session_cookie(uid):
    return jwt.encode(dict(user_id=uid, email=uid + '@example.com', name=uid, provider='google'), SECRET, algorithm='HS256')


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    return verifier, challenge


def register(client, **metadata):
    body = {'client_name': 'ChatGPT', 'redirect_uris': [REDIRECT], 'token_endpoint_auth_method': 'none', **metadata}
    response = client.post('/oauth/register', json=body)
    assert response.status_code == 201, response.text
    return response.json()


def authorize_params(client_id, challenge, **extra):
    return {'response_type': 'code', 'client_id': client_id, 'redirect_uri': REDIRECT, 'state': 'xyz',
            'code_challenge': challenge, 'code_challenge_method': 'S256', 'scope': 'read write',
            'resource': 'http://localhost:8000/mcp', **extra}


def approve(client, params, uid='a', allow_write=True):
    client.cookies.set('ppapp_session', session_cookie(uid))
    page = client.get('/oauth/authorize', params=params)
    assert page.status_code == 200 and 'Approve' in page.text, page.text
    assert page.headers['x-frame-options'] == 'DENY'
    consent = unescape(re.search(r'name="consent" value="([^"]+)"', page.text).group(1))
    form = {'consent': consent, 'decision': 'approve'}
    if allow_write:
        form['allow_write'] = '1'
    response = client.post('/oauth/authorize', data=form, follow_redirects=False)
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers['location'])
    assert f'{location.scheme}://{location.netloc}{location.path}' == REDIRECT
    query = parse_qs(location.query)
    assert query['state'] == ['xyz'] and query['iss'] == ['http://localhost:8000']
    return query['code'][0]


def exchange(client, client_id, code, verifier, **extra):
    return client.post('/oauth/token', data={'grant_type': 'authorization_code', 'client_id': client_id, 'code': code,
                                             'redirect_uri': REDIRECT, 'code_verifier': verifier, **extra})


def test_discovery_and_bearer_challenge(env):
    app, _ = env
    with TestClient(app) as client:
        resource = client.get('/.well-known/oauth-protected-resource').json()
        assert resource['resource'] == 'http://localhost:8000/mcp'
        assert resource['authorization_servers'] == ['http://localhost:8000']
        assert client.get('/.well-known/oauth-protected-resource/mcp').json() == resource
        server = client.get('/.well-known/oauth-authorization-server').json()
        assert server['issuer'] == 'http://localhost:8000'
        assert server['code_challenge_methods_supported'] == ['S256']
        assert server['registration_endpoint'] == 'http://localhost:8000/oauth/register'
        unauthenticated = client.post('/mcp', json={})
        assert unauthenticated.status_code == 401
        assert unauthenticated.headers['www-authenticate'] == (
            'Bearer resource_metadata="http://localhost:8000/.well-known/oauth-protected-resource"')
        invalid = client.post('/mcp', json={}, headers={'Authorization': 'Bearer et_oat_nope'})
        assert invalid.status_code == 401 and 'error="invalid_token"' in invalid.headers['www-authenticate']


def test_registration_validation(env):
    app, _ = env
    with TestClient(app) as client:
        for uris in [[], ['http://evil.example/cb'], ['https://x.example/cb#frag'], ['javascript:alert(1)'], 'https://x']:
            response = client.post('/oauth/register', json={'redirect_uris': uris})
            assert response.status_code == 400 and response.json()['error'] == 'invalid_redirect_uri'
        assert client.post('/oauth/register', json={'redirect_uris': [REDIRECT], 'token_endpoint_auth_method': 'private_key_jwt'}).status_code == 400
        assert client.post('/oauth/register', content=b'not json').status_code == 400
        public = register(client)
        assert 'client_secret' not in public
        confidential = register(client, token_endpoint_auth_method='client_secret_post')
        assert confidential['client_secret'].startswith('et_ocs_')
        assert register(client, redirect_uris=['http://localhost:6274/oauth/callback'])['client_id']


def test_full_flow_scopes_refresh_and_mcp_access(env):
    app, sessions = env
    verifier, challenge = pkce()

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url='http://localhost:8000') as http:
                registration = await http.post('/oauth/register', json={'client_name': 'ChatGPT', 'redirect_uris': [REDIRECT],
                                                                         'token_endpoint_auth_method': 'none'})
                assert registration.status_code == 201
                client = registration.json()
                params = authorize_params(client['client_id'], challenge)
                login = await http.get('/oauth/authorize', params=params)
                assert login.status_code == 200 and 'Sign in to Eigentask' in login.text
                code = await _approve(http, params, allow_write=False)
                bad = await http.post('/oauth/token', data={'grant_type': 'authorization_code', 'client_id': client['client_id'],
                                                           'code': code, 'redirect_uri': REDIRECT, 'code_verifier': 'x' * 43})
                assert bad.status_code == 400 and bad.json()['error'] == 'invalid_grant'
                tokens = await http.post('/oauth/token', data={'grant_type': 'authorization_code', 'client_id': client['client_id'],
                                                              'code': code, 'redirect_uri': REDIRECT, 'code_verifier': verifier,
                                                              'resource': 'http://localhost:8000/mcp'})
                assert tokens.status_code == 200, tokens.text
                assert tokens.headers['cache-control'] == 'no-store'
                body = tokens.json()
                assert body['scope'] == 'read' and body['token_type'] == 'Bearer' and body['expires_in'] == 3600
                assert body['access_token'].startswith('et_oat_') and body['refresh_token'].startswith('et_ort_')

            async with httpx.AsyncClient(transport=transport, headers={'Authorization': 'Bearer ' + body['access_token']}) as authed:
                async with streamable_http_client('http://localhost:8000/mcp', http_client=authed) as (read, send, _):
                    async with ClientSession(read, send) as session:
                        await session.initialize()
                        goals = await session.call_tool('list_goals', {})
                        assert not goals.isError
                        assert [goal['id'] for goal in goals.structuredContent['goals']] == ['aannual']
                        denied = await session.call_tool('create_goal', {'type': 'annual', 'title': 'Nope'})
                        assert denied.isError and denied.structuredContent['error']['code'] == 'forbidden'

            async with httpx.AsyncClient(transport=transport, base_url='http://localhost:8000') as http:
                refreshed = await http.post('/oauth/token', data={'grant_type': 'refresh_token', 'client_id': client['client_id'],
                                                                 'refresh_token': body['refresh_token']})
                assert refreshed.status_code == 200
                rotated = refreshed.json()
                assert rotated['refresh_token'] != body['refresh_token']
                reused = await http.post('/oauth/token', data={'grant_type': 'refresh_token', 'client_id': client['client_id'],
                                                              'refresh_token': body['refresh_token']})
                assert reused.status_code == 400 and reused.json()['error'] == 'invalid_grant'
                # Old access token survives the refresh until it expires.
                ok = await http.post('/mcp', headers={'Authorization': 'Bearer ' + body['access_token']}, json={})
                assert ok.status_code != 401

                http.cookies.set('ppapp_session', session_cookie('b'))
                assert (await http.get('/api/v1/oauth/grants')).json() == []
                http.cookies.set('ppapp_session', session_cookie('a'))
                grants = (await http.get('/api/v1/oauth/grants')).json()
                assert len(grants) == 1 and grants[0]['client_name'] == 'ChatGPT'
                assert grants[0]['redirect_host'] == 'chatgpt.com' and grants[0]['scopes'] == ['read']
                assert (await http.delete('/api/v1/oauth/grants/' + grants[0]['id'],
                                          headers={'Origin': 'https://untrusted.example'})).status_code == 403
                assert (await http.delete('/api/v1/oauth/grants/' + grants[0]['id'])).status_code == 204
                http.cookies.clear()
                for token in [body['access_token'], rotated['access_token']]:
                    assert (await http.post('/mcp', headers={'Authorization': 'Bearer ' + token}, json={})).status_code == 401
                again = await http.post('/oauth/token', data={'grant_type': 'refresh_token', 'client_id': client['client_id'],
                                                             'refresh_token': rotated['refresh_token']})
                assert again.status_code == 400

    asyncio.run(run())


async def _approve(http, params, allow_write):
    http.cookies.set('ppapp_session', session_cookie('a'))
    page = await http.get('/oauth/authorize', params=params)
    assert page.status_code == 200 and 'Approve' in page.text, page.text
    consent = unescape(re.search(r'name="consent" value="([^"]+)"', page.text).group(1))
    form = {'consent': consent, 'decision': 'approve'}
    if allow_write:
        form['allow_write'] = '1'
    response = await http.post('/oauth/authorize', data=form, headers={'Origin': 'http://localhost:8000'})
    http.cookies.clear()
    assert response.status_code == 303, response.text
    return parse_qs(urlsplit(response.headers['location']).query)['code'][0]


def test_code_is_single_use_and_replay_revokes(env):
    app, sessions = env
    verifier, challenge = pkce()
    with TestClient(app) as client:
        registered = register(client)
        code = approve(client, authorize_params(registered['client_id'], challenge))
        first = exchange(client, registered['client_id'], code, verifier)
        assert first.status_code == 200 and first.json()['scope'] == 'read write'
        replay = exchange(client, registered['client_id'], code, verifier)
        assert replay.status_code == 400 and replay.json()['error'] == 'invalid_grant'
        assert client.post('/mcp', json={}, headers={'Authorization': 'Bearer ' + first.json()['access_token']}).status_code == 401


def test_confidential_client_basic_auth_and_mismatches(env):
    app, _ = env
    verifier, challenge = pkce()
    with TestClient(app) as client:
        registered = register(client, token_endpoint_auth_method='client_secret_basic')
        other = register(client)
        code = approve(client, authorize_params(registered['client_id'], challenge))
        assert exchange(client, registered['client_id'], code, verifier).status_code == 401  # secret missing
        assert exchange(client, other['client_id'], code, verifier).json()['error'] == 'invalid_grant'
        wrong_uri = client.post('/oauth/token', auth=(registered['client_id'], registered['client_secret']),
                                data={'grant_type': 'authorization_code', 'code': code, 'redirect_uri': REDIRECT + '/x',
                                      'code_verifier': verifier})
        assert wrong_uri.json()['error'] == 'invalid_grant'
        good = client.post('/oauth/token', auth=(registered['client_id'], registered['client_secret']),
                           data={'grant_type': 'authorization_code', 'code': code, 'redirect_uri': REDIRECT,
                                 'code_verifier': verifier})
        assert good.status_code == 200, good.text
        assert client.post('/oauth/token', data={'grant_type': 'password', 'client_id': other['client_id']}).json()['error'] == 'unsupported_grant_type'


def test_authorize_errors_consent_binding_and_deny(env):
    app, _ = env
    _, challenge = pkce()
    with TestClient(app) as client:
        registered = register(client)
        cid = registered['client_id']
        # Untrusted redirect targets get an error page, never a redirect.
        for params in [authorize_params('unknown', challenge), authorize_params(cid, challenge, redirect_uri='https://evil.example/cb')]:
            response = client.get('/oauth/authorize', params=params, follow_redirects=False)
            assert response.status_code == 400 and 'Cannot connect' in response.text
        for extra, error in [({'code_challenge_method': 'plain'}, 'invalid_request'), ({'code_challenge': ''}, 'invalid_request'),
                             ({'response_type': 'token'}, 'unsupported_response_type'),
                             ({'resource': 'https://other.example/mcp'}, 'invalid_target')]:
            response = client.get('/oauth/authorize', params=authorize_params(cid, challenge, **extra), follow_redirects=False)
            assert response.status_code == 302
            assert parse_qs(urlsplit(response.headers['location']).query)['error'] == [error]

        client.cookies.set('ppapp_session', session_cookie('a'))
        page = client.get('/oauth/authorize', params=authorize_params(cid, challenge))
        consent = unescape(re.search(r'name="consent" value="([^"]+)"', page.text).group(1))
        client.cookies.set('ppapp_session', session_cookie('b'))
        assert client.post('/oauth/authorize', data={'consent': consent, 'decision': 'approve'}).status_code == 403
        client.cookies.set('ppapp_session', session_cookie('a'))
        assert client.post('/oauth/authorize', headers={'Origin': 'https://evil.example'},
                           data={'consent': consent, 'decision': 'approve'}).status_code == 403
        assert client.post('/oauth/authorize', data={'consent': 'forged', 'decision': 'approve'}).status_code == 400
        denied = client.post('/oauth/authorize', data={'consent': consent, 'decision': 'deny'}, follow_redirects=False)
        assert denied.status_code == 303
        assert parse_qs(urlsplit(denied.headers['location']).query)['error'] == ['access_denied']


def test_expired_access_token_and_pats_still_work(env):
    app, sessions = env
    verifier, challenge = pkce()
    with TestClient(app) as client:
        registered = register(client)
        tokens = exchange(client, registered['client_id'], approve(client, authorize_params(registered['client_id'], challenge)), verifier).json()
        client.cookies.clear()
        auth = {'Authorization': 'Bearer ' + tokens['access_token']}
        assert client.post('/mcp', json={}, headers=auth).status_code != 401
        with sessions() as db:
            row = db.get(OAuthAccessToken, digest(tokens['access_token']))
            row.expires_at = now() - timedelta(seconds=1)
            db.commit()
            _, pat = TokenService(db).create('a', 'Claude', ['read'])
        assert client.post('/mcp', json={}, headers=auth).status_code == 401
        assert client.post('/mcp', json={}, headers={'Authorization': 'Bearer ' + pat}).status_code != 401


def test_login_return_to_only_allows_consent_page():
    assert safe_return_to('/oauth/authorize?client_id=x&state=y') == '/oauth/authorize?client_id=x&state=y'
    for value in [None, '', '/', 'https://evil.example/oauth/authorize?x', '//evil.example/oauth/authorize?',
                  '/oauth/authorize', '/oauth/authorize?\r\nSet-Cookie: x', '/oauth/authorize?\\evil']:
        assert safe_return_to(value) is None

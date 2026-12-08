"""Browser cookie bridge cannot bypass origin checks or choose bearer identities."""
import pytest
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.models import RateLimitBucket, User
from app.security.web_bridge import WebAPIBridge


@pytest.mark.asyncio
async def test_signup_username_check_reads_exact_names_and_is_rate_limited(db, monkeypatch):
    from uuid import uuid4

    from app.api import auth_api

    monkeypatch.setattr(settings, 'CORS_ORIGINS', 'http://test')
    monkeypatch.setattr(settings, 'AUTH_REGISTRATION_ENABLED', True)
    monkeypatch.setattr(settings, 'AUTH_REQUESTS_PER_MINUTE', 2)

    async def no_bloom(*_):
        pytest.fail('Availability must be accurate even for names absent from the Bloom filter')

    monkeypatch.setattr(auth_api.registration_bloom, 'might_contain', no_bloom)
    async with db() as session:
        session.add(User(username='legacy_user', password_hash=uuid4().hex, is_active=False))
        await session.commit()

    app = FastAPI()
    app.add_middleware(WebAPIBridge)
    app.include_router(auth_api.router, prefix='/api')
    async with AsyncClient(transport=ASGITransport(app), base_url='http://test') as client:
        path = '/web-api/auth/username-availability'
        headers = {'X-Career-Web': '1', 'Origin': 'http://test'}
        denied = await client.post(path, json={'username': 'legacy_user'}, headers={'X-Career-Web': '1'})
        assert denied.status_code == 403
        taken = await client.post(path, json={'username': 'Legacy_User'}, headers=headers)
        assert taken.status_code == 200 and taken.json() == {'available': False}
        assert taken.headers['Cache-Control'] == 'no-store'
        free = await client.post(path, json={'username': 'new_user'}, headers=headers)
        assert free.status_code == 200 and free.json() == {'available': True}
        limited = await client.post(path, json={'username': 'other_user'}, headers=headers)
        assert limited.status_code == 429
    async with db() as session:
        keys = (await session.scalars(select(RateLimitBucket.key))).all()
        assert keys and all(key.startswith('auth-ip:') for key in keys)


@pytest.mark.asyncio
async def test_web_bridge_authentication_and_csrf(monkeypatch):
    monkeypatch.setattr(settings, 'CORS_ORIGINS', 'http://test')
    app = FastAPI()
    app.add_middleware(WebAPIBridge)
    @app.api_route('/api/{rest:path}', methods=['GET', 'POST', 'DELETE'])
    async def echo(request: Request, rest: str):
        return {'path': request.url.path, 'authorization': request.headers.get('authorization')}
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as c:
        header = {'X-Career-Web': '1'}
        assert (await c.get('/web-api/auth/me', headers=header)).status_code == 401
        assert (await c.get('/web-api/auth/options', headers=header)).status_code == 200
        c.cookies.set(settings.AUTH_COOKIE_NAME, 'a' * 40)
        assert (await c.post('/web-api/credits/check-in', headers=header)).status_code == 403
        assert (await c.post('/web-api/credits/check-in', headers={**header,'Origin':'https://evil.test'})).status_code == 403
        response = await c.post('/web-api/mobile/jobs', headers={**header,'Origin':'http://test','Authorization':'Bearer spoofed'})
        assert response.json() == {'path':'/api/mobile/jobs','authorization':'Bearer '+'a'*40}
        assert (await c.delete('/web-api/documents/id',headers={'Origin':'http://test'})).status_code == 403

@pytest.mark.asyncio
async def test_real_browser_login_restores_cookie_session_and_enforces_admin(db, monkeypatch):
    import uuid

    from app.api import auth_api, credits_api
    from app.core.models import User
    from app.security import auth
    monkeypatch.setattr(settings, 'CORS_ORIGINS', 'http://test')
    monkeypatch.setattr(settings, 'AUTH_COOKIE_SECURE', False)
    async def no_limits(*args, **kwargs):
        return None
    monkeypatch.setattr(auth_api, 'consume_limits', no_limits)
    monkeypatch.setattr(auth, 'consume_limits', no_limits)
    username = 'vue_' + uuid.uuid4().hex[:12]
    password = uuid.uuid4().hex
    async with db() as session:
        session.add(User(id=uuid.uuid4(), username=username, password_hash=auth.hash_password(password),
                         is_active=True, is_admin=False))
        await session.commit()
    app = FastAPI()
    app.add_middleware(WebAPIBridge)
    app.include_router(auth_api.router, prefix='/api')
    app.include_router(credits_api.router, prefix='/api')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        response = await client.post('/api/auth/browser-login', data={
            'username':username,'password':password,'return_to':'http://test/'}, headers={'Origin':'http://test'})
        assert response.status_code == 200, response.text
        assert 'httponly' in response.headers['set-cookie'].lower()
        header = {'X-Career-Web':'1'}
        me = await client.get('/web-api/auth/me', headers=header)
        assert me.status_code == 200 and me.json()['username'] == username
        assert 'access_token' not in me.json()
        assert (await client.get('/web-api/credits/me', headers=header)).status_code == 200
        assert (await client.get('/web-api/credits/admin/users', headers=header)).status_code == 403
        assert (await client.post('/web-api/credits/check-in', headers=header)).status_code == 403
        result = await client.post('/api/auth/browser-logout', data={'return_to':'http://test/'}, headers={'Origin':'http://test'})
        assert result.status_code == 200
        assert (await client.get('/web-api/auth/me', headers=header)).status_code == 401

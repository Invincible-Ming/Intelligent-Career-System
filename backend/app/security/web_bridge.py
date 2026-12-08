"""Same-origin Vue requests use the existing HttpOnly session, never JS tokens."""
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core.config import settings


class WebAPIBridge:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or not scope['path'].startswith('/web-api/'):
            return await self.app(scope, receive, send)
        request = Request(scope)
        origin = request.headers.get('origin', '')
        parsed = urlsplit(origin)
        if (request.headers.get('x-career-web') != '1'
                or (request.method not in {'GET', 'HEAD'} and
                    (origin not in settings.cors_origin_list or parsed.hostname != request.url.hostname))):
            return await JSONResponse({'detail': '不允许此来源访问'}, status_code=403)(scope, receive, send)
        token = request.cookies.get(settings.AUTH_COOKIE_NAME, '')
        public = scope['path'] in {'/web-api/auth/options', '/web-api/auth/register', '/web-api/auth/username-availability'}
        if not public and not 32 <= len(token) <= 128:
            return await JSONResponse({'detail': '请先登录'}, status_code=401)(scope, receive, send)
        # Existing owner checks, quotas, billing and job leases see the original
        # API path and authentication format. Never accept a browser bearer.
        scope = dict(scope)
        scope['path'] = '/api/' + scope['path'][len('/web-api/'):]
        scope['raw_path'] = scope['path'].encode()
        scope['headers'] = [(k, v) for k, v in scope['headers'] if k.lower() != b'authorization']
        if 32 <= len(token) <= 128:
            scope['headers'].append((b'authorization', ('Bearer ' + token).encode()))
        await self.app(scope, receive, send)

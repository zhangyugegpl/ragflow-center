import hashlib
import hmac
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from .core import AppError, as_utc, public_value
from .db import engine_for, init_db, session_factory
from .models import File, Operator, Run, now
from .settings import get_settings, sql_length_override


def error_json(code, message, fields=None):
    return {'error': {'code': code, 'message': message, 'fields': fields or []}}


class RequestLimit:
    def __init__(self, app, maximum):
        self.app, self.maximum = app, maximum

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        received = 0
        exceeded, answered = False, False
        maximum = scope.get('state', {}).get('body_limit', self.maximum)
        async def bounded_receive():
            nonlocal received, exceeded
            message = await receive()
            received += len(message.get('body', b''))
            if received > maximum:
                exceeded = True
                raise AppError('INPUT_TOO_LARGE', '请求体超过部署限制', 413)
            return message
        async def bounded_send(message):
            nonlocal answered
            if exceeded:
                # Multipart parsing may translate a receive exception into HTTP 400.
                if not answered:
                    answered = True
                    await JSONResponse(error_json('INPUT_TOO_LARGE', '请求体超过部署限制'), status_code=413)(scope, receive, send)
                return
            await send(message)
        await self.app(scope, bounded_receive, bounded_send)


def create_app(settings=None):
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app):
        init_db(settings)
        from .routes.imports import recover_receives
        recover_receives(settings, app.state.session_factory)
        yield

    app = FastAPI(title='RAGFlow 知识库运营中心', version='1.0', lifespan=lifespan)
    app.state.settings = settings
    app.state.session_factory = session_factory(settings)
    app.add_middleware(RequestLimit, maximum=settings.max_request_bytes)

    @app.exception_handler(AppError)
    async def application_error(request, exc):
        return JSONResponse(error_json(exc.code, exc.message, exc.fields), status_code=exc.status)

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        response = JSONResponse(error_json('INTERNAL_ERROR', '服务内部错误，请检查部署日志'), status_code=500)
        # ServerErrorMiddleware sits outside CORS, so its fallback needs the same allowed origin.
        origin = request.headers.get('Origin')
        if origin in settings.allowed_origins:
            response.headers.update({'Access-Control-Allow-Origin': origin, 'Access-Control-Allow-Credentials': 'true', 'Vary': 'Origin'})
        return response

    async def validation_error(request, exc):
        fields = [{'field': '.'.join(str(part) for part in item['loc'] if part not in {'body', 'query', 'path'}),
                   'message': item['msg']} for item in exc.errors()]
        return JSONResponse(error_json('INVALID_INPUT', '请求参数不合法', fields), status_code=422)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(ValidationError, validation_error)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse(error_json('NOT_FOUND' if exc.status_code == 404 else 'INVALID_INPUT',
                                       '资源不存在' if exc.status_code == 404 else '请求无法处理'), status_code=exc.status_code)

    active_receives = 0

    @app.middleware('http')
    async def authentication(request: Request, call_next):
        nonlocal active_receives
        receiving = False
        if not request.url.path.startswith('/ops/api/v1'):
            return await call_next(request)
        sql_length_token = sql_length_override.set(settings.max_sql_length)
        try:
            write = request.method not in {'GET', 'HEAD', 'OPTIONS'}
            if (write or request.method == 'OPTIONS') and request.headers.get('Origin') not in settings.allowed_origins:
                raise AppError('ORIGIN_REJECTED', '请求来源不允许', 403)
            length = request.headers.get('Content-Length')
            if length and (not length.isdigit() or int(length) > settings.max_request_bytes):
                raise AppError('INPUT_TOO_LARGE', '请求体超过部署限制', 413)
            if request.url.path != '/ops/api/v1/auth/login' and request.method != 'OPTIONS':
                token = request.cookies.get('ops_session', '')
                with app.state.session_factory() as db:
                    account = db.get(Operator, 1)
                    if not token or not account or not account.session_hash or not account.expires_at or as_utc(account.expires_at) <= now() or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), account.session_hash):
                        raise AppError('UNAUTHENTICATED', '请登录或会话已失效', 401)
                    if write and (not request.headers.get('X-CSRF-Token') or not hmac.compare_digest(request.headers['X-CSRF-Token'], account.csrf_token or '')):
                        raise AppError('CSRF_REJECTED', 'CSRF 校验失败，请刷新页面', 403)
                    match = re.fullmatch('/ops/api/v1/imports/([^/]+)/files/([^/]+)/content', request.url.path)
                    if request.method == 'PUT' and match:
                        item = db.get(File, match[2])
                        run = db.get(Run, match[1])
                        if not item or not run or run.kind != 'IMPORT' or item.import_run_id != run.id:
                            raise AppError('NOT_FOUND', '文件不属于本次导入', 404)
                        request.state.body_limit = min(settings.max_request_bytes, item.size_bytes + 65536)
                        if active_receives >= settings.max_parallel_receives:
                            raise AppError('RECEIVE_LIMIT_REACHED', '并行接收数超过部署限制，请稍后重传', 429)
                        active_receives += 1
                        receiving = True
                    elif request.method == 'POST' and request.url.path == '/ops/api/v1/metadata/previews/csv':
                        request.state.body_limit = min(settings.max_request_bytes, settings.max_csv_bytes + 65536)
            return await call_next(request)
        except AppError as exc:
            return JSONResponse(error_json(exc.code, exc.message, exc.fields), status_code=exc.status)
        finally:
            sql_length_override.reset(sql_length_token)
            if receiving:
                active_receives -= 1

    @app.get('/health')
    def health():
        from sqlalchemy import text
        with engine_for(settings.database_url).connect() as db:
            db.execute(text('SELECT 1'))
        return {'ok': True}

    from .routes import auth, configurations, downloads, imports, jobs, local_files, notifications, task_deletions
    for module in (auth, configurations, downloads, imports, jobs, local_files, notifications, task_deletions):
        app.include_router(module.router, prefix='/ops/api/v1')
    app.add_middleware(CORSMiddleware, allow_origins=list(settings.allowed_origins), allow_credentials=True,
                       allow_methods=['GET', 'POST', 'PATCH', 'PUT', 'DELETE', 'OPTIONS'],
                       allow_headers=['Content-Type', 'X-CSRF-Token', 'Idempotency-Key'])
    return app

import hashlib
import hmac
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select

from app.core import AppError, as_utc, verify_password
from app.models import Operator, now
from app.schemas import Login
from .common import database

router = APIRouter()


def session_json(operator):
    return {'username': operator.username, 'csrf_token': operator.csrf_token, 'expires_at': as_utc(operator.expires_at)}


@router.post('/auth/login')
def login(body: Login, request: Request, response: Response, db=Depends(database, scope='function')):
    operator = db.scalar(select(Operator).where(Operator.id == 1).with_for_update())
    current = now()
    if operator.blocked_until and as_utc(operator.blocked_until) > current:
        raise AppError('LOGIN_RATE_LIMITED', '登录过于频繁，请稍后重试', 429)
    if operator.blocked_until:
        operator.failed_count = 0
        operator.blocked_until = None
    password_ok = verify_password(body.password, operator.password_hash)
    if not hmac.compare_digest(body.username.encode(), operator.username.encode()) or not password_ok:
        operator.failed_count += 1
        if operator.failed_count >= 5:
            operator.blocked_until = current + timedelta(minutes=5)
        db.commit()
        raise AppError('INVALID_CREDENTIALS', '账号或密码错误', 401)
    token = secrets.token_urlsafe(32)
    operator.session_hash = hashlib.sha256(token.encode()).hexdigest()
    operator.csrf_token = secrets.token_urlsafe(32)
    operator.expires_at = current + timedelta(hours=request.app.state.settings.session_hours)
    operator.failed_count = 0
    operator.blocked_until = None
    response.set_cookie('ops_session', token, httponly=True, secure=request.app.state.settings.cookie_secure,
                        samesite='lax', max_age=request.app.state.settings.session_hours * 3600)
    return session_json(operator)


@router.get('/auth/session')
def session(db=Depends(database, scope='function')):
    return session_json(db.get(Operator, 1))


@router.post('/auth/logout')
def logout(response: Response, db=Depends(database, scope='function')):
    operator = db.get(Operator, 1)
    operator.session_hash = operator.csrf_token = operator.expires_at = None
    response.delete_cookie('ops_session', httponly=True, samesite='lax')
    return {'logged_out': True}

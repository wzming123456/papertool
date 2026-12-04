import base64
import hashlib
import hmac
import io
import re
import secrets
import threading
import time
from collections import OrderedDict, deque

import pyotp
import qrcode
from cryptography.fernet import Fernet
from flask import Response, jsonify, session
from qrcode.image.svg import SvgPathImage
from werkzeug.security import check_password_hash, generate_password_hash

from .risk import Validation


class Auth:
    def __init__(self, store, app_secret):
        self.store = store
        material = hmac.digest(app_secret.encode(), b"papertool/totp-at-rest/v1", hashlib.sha256)
        self.fernet = Fernet(base64.urlsafe_b64encode(material))
        self.attempts = OrderedDict()
        self.lock = threading.Lock()
        self.password_slot = threading.BoundedSemaphore(1)
        self.dummy_hash = generate_password_hash(secrets.token_hex(16))

    def throttle(self, action, identity):
        now = time.monotonic()
        key = (action, identity)
        with self.lock:
            while self.attempts and now - next(iter(self.attempts.values()))[-1] >= 300:
                self.attempts.popitem(last=False)
            if key not in self.attempts and len(self.attempts) >= 4096:
                return False
            attempts = self.attempts.setdefault(key, deque())
            while attempts and now - attempts[0] >= 300:
                attempts.popleft()
            if len(attempts) >= 12:
                return False
            attempts.append(now)
            self.attempts.move_to_end(key)
            return True

    def create_user(self, username, password):
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username) or not 12 <= len(password) <= 256:
            raise Validation("用户名用 3–40 位字母、数字或 ._-，密码至少 12 位。")
        seed = self.fernet.encrypt(pyotp.random_base32().encode()).decode()
        self.store.add_user(username, generate_password_hash(password), seed)

    def totp(self, user):
        return pyotp.TOTP(self.fernet.decrypt(user["encrypted_totp"].encode()).decode())

    def start(self, payload, client_address):
        if not self.throttle("password", client_address):
            return jsonify(error="尝试次数过多，请稍后再试。"), 429
        username = str(payload.get("username", ""))[:128]
        password = str(payload.get("password", ""))[:256]
        user = self.store.user(username)
        if not self.password_slot.acquire(blocking=False):
            return jsonify(error="正在验证另一条登录请求，请稍后再试。"), 429
        try:
            valid = check_password_hash(user["password_hash"] if user else self.dummy_hash, password)
        finally:
            self.password_slot.release()
        if not user or not valid:
            return jsonify(error="用户名或密码错误。"), 401
        session.clear()
        session["pending_user"] = user["username"]
        session["pending_until"] = time.time() + 300
        return jsonify(step="totp", enroll=user["last_totp_step"] == -1, csrf=csrf_token())

    def pending_user(self):
        waiting = session.get("pending_user")
        if waiting and session.get("pending_until", 0) > time.time():
            return self.store.user(waiting)
        return None

    def finish(self, payload):
        user = self.pending_user()
        if not user:
            return jsonify(error="验证步骤已过期，请重新登录。"), 401
        if not self.throttle("totp", user["username"]):
            return jsonify(error="尝试次数过多，请稍后再试。"), 429
        code = str(payload.get("code", ""))
        if not re.fullmatch(r"[0-9]{6}", code):
            return jsonify(error="请输入认证器中的 6 位动态码。"), 400
        totp = self.totp(user)
        step = int(time.time() // totp.interval)
        valid_steps = [s for s in (step, step - 1, step + 1)
                       if hmac.compare_digest(totp.generate_otp(s), code)]
        if not valid_steps or not self.store.consume_totp(user["username"], max(valid_steps)):
            return jsonify(error="动态码无效、已过期或已使用。"), 401
        session.clear()
        session.permanent = True
        session["actor"] = user["username"]
        return jsonify(ok=True, user=user["username"], csrf=csrf_token())

    def enrollment(self, *, manual=False):
        user = self.pending_user()
        if not user or user["last_totp_step"] != -1:
            return jsonify(error="没有待绑定的认证器。"), 403
        totp = self.totp(user)
        if manual:
            return jsonify(secret=totp.secret, period=totp.interval)
        uri = totp.provisioning_uri(name=user["username"], issuer_name="Alpaca Paper Desk")
        image = qrcode.make(uri, image_factory=SvgPathImage, box_size=5)
        buffer = io.BytesIO()
        image.save(buffer)
        return Response(buffer.getvalue(), mimetype="image/svg+xml")


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]

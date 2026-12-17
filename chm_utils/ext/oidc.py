import base64
import hashlib
import hmac
import os
import secrets
import time
from datetime import timedelta
from urllib.parse import urlencode

import jwt
import requests
from flask import Blueprint, Response, current_app, redirect, request, session

from chm_utils.ext import auth

SCOPE = "openid email profile"
LIFETIME = timedelta(days=1)
LOGIN_TTL = 15 * 60
MAX_PENDING_LOGINS = 3


class LoginError(Exception):
    pass


class Client:
    def __init__(self, url_prefix):
        self.id = os.environ["AUTH_CLIENT_ID"]
        self.secret = os.environ["AUTH_CLIENT_SECRET"]
        self.url_prefix = url_prefix

    def user(self):
        user = session.get("user")
        if not user or user["auth_time"] + LIFETIME.total_seconds() <= time.time():
            return None
        return user

    def redirect_uri(self):
        return f"{request.host_url.rstrip('/')}{self.url_prefix}/callback"

    def login_redirect(self):
        # a background request can't follow the login, and would push out a login under way
        if request.method != "GET" or request.headers.get("Sec-Fetch-Mode", "navigate") != "navigate":
            return Response("Login required", status=401)
        return self.start_login(request.url)

    def start_login(self, next_url):
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        now = int(time.time())
        pending = {k: v for k, v in session.get("logins", {}).items() if v["at"] > now - LOGIN_TTL}
        newest = sorted(pending, key=lambda k: pending[k]["at"])[-(MAX_PENDING_LOGINS - 1):]
        session["logins"] = {
            **{k: pending[k] for k in newest},
            state: {"nonce": nonce, "verifier": verifier, "next": next_url[:1000], "at": now},
        }
        session.permanent = True
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = urlencode({
            "response_type": "code",
            "client_id": self.id,
            "redirect_uri": self.redirect_uri(),
            "scope": SCOPE,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return redirect(f"{auth._issuer()}/authorize?{query}")

    def complete_login(self):
        """Exchange the code for the user, and return the URL the login started from."""
        login = session.get("logins", {}).get(request.args.get("state", ""))
        if not login or login["at"] <= time.time() - LOGIN_TTL:
            raise LoginError("unknown or expired state")
        if not request.args.get("code"):
            raise LoginError(request.args.get("error", "no code"))
        response = requests.post(
            f"{auth._issuer()}/token",
            data={
                "grant_type": "authorization_code",
                "code": request.args["code"],
                "redirect_uri": self.redirect_uri(),
                "code_verifier": login["verifier"],
            },
            auth=(self.id, self.secret),
            timeout=10,
        )
        if response.status_code != 200:
            raise LoginError(f"token endpoint answered {response.status_code}")
        try:
            token = response.json()["id_token"]
            claims = jwt.decode(
                token,
                auth._signing_key(token),
                algorithms=["RS256"],
                audience=self.id,
                issuer=auth._issuer(),
                options={"require": ["exp", "iat", "iss", "aud", "email", "auth_time", "nonce"]},
            )
        except (KeyError, ValueError, jwt.PyJWTError) as error:
            raise LoginError("invalid id_token") from error
        if not hmac.compare_digest(claims["nonce"], login["nonce"]):
            raise LoginError("nonce mismatch")
        others = {k: v for k, v in session["logins"].items() if k != request.args["state"]}
        session.clear()
        session.permanent = True
        if others:
            session["logins"] = others
        session["user"] = {k: claims.get(k) for k in ("email", "name", "auth_time")}
        return login["next"]


def register(flask, url_prefix):
    client = Client(url_prefix)
    local = os.environ.get("STAGE", "local").lower() in ("local", "test")
    flask.config.update(
        SECRET_KEY=hmac.new(client.secret.encode(), b"session", hashlib.sha256).hexdigest(),
        SESSION_COOKIE_NAME="chm_login" if local else "__Host-chm_login",
        SESSION_COOKIE_DOMAIN=False,
        SESSION_COOKIE_PATH="/",
        SESSION_COOKIE_SECURE=not local,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=LIFETIME,
    )
    flask.extensions["chm_auth_client"] = client
    routes = Blueprint("chm_auth_client", __name__, url_prefix=url_prefix)

    @routes.get("/login")
    def login():
        return client.start_login(request.host_url)

    @routes.get("/callback")
    def callback():
        try:
            return redirect(client.complete_login())
        except LoginError as error:
            current_app.logger.warning("login failed: %s", error)
            if request.args.get("error") == "access_denied":
                return Response("Kein Zugang für dieses Konto", status=403)
            return Response("Anmeldung fehlgeschlagen. Bitte die Seite neu öffnen.", status=400)

    @routes.get("/logout")
    def logout():
        session.clear()
        return redirect(f"{auth._issuer()}/logout")

    flask.register_blueprint(routes)

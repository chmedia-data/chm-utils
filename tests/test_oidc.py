import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from dash import Dash, html
from flask import Flask

from chm_utils.ext import auth, oidc

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ISSUER = "https://auth.example"
SITE = "https://app.example"
COOKIE = "__Host-chm_login"


class ChmAuth:
    """The token endpoint: answers with an id_token for the last login started."""

    def __init__(self):
        self.status = 200
        self.claims = {}
        self.key = KEY
        self.requests = []

    def post(self, url, data, auth, timeout):
        self.requests.append((url, data, auth))
        now = int(time.time())
        claims = {
            "iss": ISSUER, "aud": "my-app", "iat": now, "exp": now + 60, "auth_time": now,
            "email": "ada@example.com", "name": "Ada", "nonce": self.nonce, **self.claims,
        }
        token = jwt.encode({k: v for k, v in claims.items() if v is not None}, self.key, algorithm="RS256")

        class Response:
            status_code = self.status

            @staticmethod
            def json():
                return {"id_token": token}

        return Response


@pytest.fixture()
def chm_auth(monkeypatch):
    server = ChmAuth()
    monkeypatch.setattr(oidc.requests, "post", server.post)
    monkeypatch.setattr(auth, "_signing_key", lambda token: KEY.public_key())
    return server


@pytest.fixture()
def app(monkeypatch):
    for key, value in {
        "AUTH_CLIENT_ID": "my-app", "AUTH_CLIENT_SECRET": "app-secret", "AUTH_ISSUER": ISSUER, "STAGE": "dev",
    }.items():
        monkeypatch.setenv(key, value)
    flask = auth.register_client(Flask("app"))

    @flask.route("/page", methods=["GET", "POST"])
    @auth.login_required
    def page():
        return auth.current_user()["email"]

    return flask


@pytest.fixture()
def client(app):
    return app.test_client()


def get(client, url, **kwargs):
    return client.get(url, base_url=SITE, **kwargs)


def start(client, chm_auth, url="/page?a=1"):
    response = get(client, url)
    assert response.status_code == 302
    query = {k: v[0] for k, v in parse_qs(urlsplit(response.location).query).items()}
    chm_auth.nonce = query["nonce"]
    return response, query


def finish(client, query, **args):
    return get(client, "/auth/callback", query_string={"state": query["state"], "code": "the-code", **args})


def test_login_round_trip(client, chm_auth):
    response, query = start(client, chm_auth)
    assert response.location.startswith(f"{ISSUER}/authorize?")
    assert query["client_id"] == "my-app"
    assert query["redirect_uri"] == f"{SITE}/auth/callback"
    assert query["code_challenge_method"] == "S256"

    response = finish(client, query)

    assert response.location == f"{SITE}/page?a=1"
    assert get(client, "/page").data == b"ada@example.com"
    url, data, credentials = chm_auth.requests[0]
    assert url == f"{ISSUER}/token"
    assert credentials == ("my-app", "app-secret")
    assert data["code"] == "the-code" and data["redirect_uri"] == f"{SITE}/auth/callback"


def test_session_cookie_is_only_for_this_host(client, chm_auth):
    _, query = start(client, chm_auth)
    cookie = [h for h in finish(client, query).headers.getlist("Set-Cookie") if h.startswith(COOKIE)][0]
    assert "Domain=" not in cookie
    for attribute in ("Secure", "HttpOnly", "Path=/", "SameSite=Lax"):
        assert attribute in cookie


def test_shared_cookie_is_not_a_login(client, chm_auth):
    now = int(time.time())
    shared = jwt.encode(
        {"iss": ISSUER, "aud": "chm-session", "iat": now, "exp": now + 60, "email": "ada@example.com"}, KEY, algorithm="RS256",
    )
    assert get(client, "/page", headers={"Cookie": f"chmdtoken={shared}"}).status_code == 302


@pytest.mark.parametrize("claims", [
    {"aud": "other-app"}, {"iss": "https://evil.example"}, {"nonce": "other"}, {"nonce": None}, {"exp": 1}, {"email": None},
])
def test_wrong_id_token_is_refused(client, chm_auth, claims):
    _, query = start(client, chm_auth)
    chm_auth.claims = claims
    assert finish(client, query).status_code == 400
    assert get(client, "/page").status_code == 302


def test_id_token_of_another_key_is_refused(client, chm_auth):
    _, query = start(client, chm_auth)
    chm_auth.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert finish(client, query).status_code == 400


def test_callback_needs_the_state_of_this_browser(app, chm_auth):
    _, query = start(app.test_client(), chm_auth)
    assert finish(app.test_client(), query).status_code == 400
    assert chm_auth.requests == []


def test_state_works_once(client, chm_auth):
    _, query = start(client, chm_auth)
    assert finish(client, query).status_code == 302
    assert finish(client, query).status_code == 400


def test_refused_code_and_refused_user(client, chm_auth):
    _, query = start(client, chm_auth)
    assert finish(client, query, code="", error="access_denied").status_code == 403
    chm_auth.status = 400
    assert finish(client, query).status_code == 400


def test_two_tabs_can_log_in(client, chm_auth):
    _, first = start(client, chm_auth, "/page?tab=1")
    _, second = start(client, chm_auth, "/page?tab=2")
    for query, tab in ((first, 1), (second, 2)):
        chm_auth.nonce = query["nonce"]
        assert finish(client, query).location == f"{SITE}/page?tab={tab}"
        assert finish(client, query).status_code == 400
        assert get(client, "/page").status_code == 200


@pytest.mark.parametrize("prefix", ["/auth", "/dash/auth"])
def test_login_works_under_a_protected_dash_app(monkeypatch, app, chm_auth, prefix):
    flask = auth.register_client(Flask("dash-app"), url_prefix=prefix)
    base = "/" if prefix == "/auth" else "/dash/"
    dash = Dash("dash-app", server=flask, url_base_pathname=base)
    dash.layout = html.Div("secret")
    auth.register_dash(dash)
    client = flask.test_client()
    _, query = start(client, chm_auth, base)
    response = get(client, f"{prefix}/callback", query_string={"state": query["state"], "code": "the-code"})
    assert response.location == f"{SITE}{base}"
    assert get(client, base).status_code == 200


def test_session_stays_small_with_many_started_logins(client, chm_auth):
    for _ in range(6):
        response, _ = start(client, chm_auth, "/page?q=" + "x" * 2000)
    assert len(response.headers["Set-Cookie"]) < 4000


def test_background_requests_get_401(client, chm_auth):
    assert client.post("/page", base_url=SITE).status_code == 401
    assert get(client, "/page", headers={"Sec-Fetch-Mode": "cors"}).status_code == 401
    assert get(client, "/page", headers={"Sec-Fetch-Mode": "navigate"}).status_code == 302


def test_login_ends_a_day_after_the_microsoft_login(client, chm_auth):
    _, query = start(client, chm_auth)
    chm_auth.claims = {"auth_time": int(time.time()) - 24 * 3600 + 2}
    finish(client, query)
    assert get(client, "/page").status_code == 200
    time.sleep(2.1)
    assert get(client, "/page").status_code == 302


def test_login_and_logout_routes(client, chm_auth):
    _, query = start(client, chm_auth, "/auth/login")
    assert finish(client, query).location == f"{SITE}/"
    assert get(client, "/auth/logout").location == f"{ISSUER}/logout"
    assert get(client, "/page").status_code == 302


def test_prefix(monkeypatch, app, chm_auth):
    flask = auth.register_client(Flask("other"), url_prefix="/debug/auth")
    _, query = start(flask.test_client(), chm_auth, "/debug/auth/login")
    assert query["redirect_uri"] == f"{SITE}/debug/auth/callback"

import re

import pytest
from fastapi.testclient import TestClient

from app import auth as A
from app.main import create_app

PW = "correct horse"


@pytest.fixture
def two(settings, http):
    """The same server seen from two devices."""
    app = create_app(settings, http)
    with TestClient(app) as a:
        yield a, TestClient(app)


def setup(c, user="mark"):
    assert c.post("/api/auth/setup", json={"user": user, "password": PW}).status_code == 200


def login(c, password=PW, code="", keep=True, user="mark"):
    return c.post("/api/auth/login", json={"user": user, "password": password, "code": code, "keep": keep})


def current(secret, step=0):
    import time
    return A.totp(secret.replace(" ", ""), int(time.time() // 30) + step)


def test_rfc6238_vectors():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert [A.totp(secret, t // 30) for t in (59, 1111111109, 20000000000)] == ["287082", "081804", "353130"]


def test_off_until_first_user(two):
    a, b = two
    assert b.get("/api/spools").status_code == 200
    assert b.get("/login", follow_redirects=False).headers["location"] == "/account"
    setup(a)
    assert a.get("/api/spools").status_code == 200
    assert b.get("/api/spools").status_code == 401
    assert b.post("/api/auth/setup", json={"user": "x", "password": PW}).status_code == 409


def test_every_route_is_closed_except_the_listed_ones(two):
    a, b = two
    setup(a)
    open_routes = set()
    for route in a.app.routes:
        for method in getattr(route, "methods", None) or ():
            path = re.sub(r"\{[^}]+\}", "1", route.path)
            if b.request(method, path, follow_redirects=False).status_code != 401:
                open_routes.add((method, route.path))
    assert {r for r in open_routes if r[0] != "HEAD"} == {
        ("GET", "/health"), ("GET", "/api/state"), ("GET", "/api/orca/slots"), ("GET", "/api/export/spools"),
        ("GET", "/login"), ("GET", "/favicon.ico"), ("GET", "/api/auth/me"),
        ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"), ("POST", "/api/auth/setup")}
    assert b.get("/api/auth/me").json() == {"enabled": True, "user": None}
    assert b.get("/static/nav.js").status_code == 200
    assert b.get("/static/../api/spools").status_code == 401
    assert b.post("/api/switch", json={"slot": "Q2-1", "spool_id": 3}).status_code == 401


def test_pages_lead_to_sign_in_and_back(two):
    a, b = two
    setup(a)
    r = b.get("/s/Q2-1?a=1&b=2", headers={"accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/s/Q2-1%3Fa%3D1%26b%3D2"


def test_cookie(two):
    a, b = two
    setup(a)
    kept = login(b).headers["set-cookie"]
    assert "HttpOnly" in kept and "SameSite=lax" in kept and "Max-Age=15552000" in kept and "Secure" not in kept
    r = b.post("/api/auth/login", json={"user": "MARK", "password": PW}, headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in r.headers["set-cookie"] and "Max-Age" not in r.headers["set-cookie"]


def test_sign_out_ends_the_session(two):
    a, _ = two
    setup(a)
    token = a.cookies[A.COOKIE]
    a.post("/api/auth/logout")
    a.cookies.set(A.COOKIE, token)
    assert a.get("/api/spools").status_code == 401


def test_other_sites_cannot_post_a_form(two):
    a, b = two
    body = '{"user":"x","password":"longenough"}'
    assert b.post("/api/auth/setup", content=body, headers={"content-type": "text/plain"}).status_code == 415
    assert a.get("/api/auth/me").json()["enabled"] is False


def test_password_change_signs_other_devices_out(two):
    a, b = two
    setup(a)
    login(b)
    assert a.post("/api/auth/password", json={"password": "wrong one", "new": "another one"}).status_code == 403
    assert a.post("/api/auth/password", json={"password": PW, "new": "short"}).status_code == 400
    assert a.post("/api/auth/password", json={"password": PW, "new": "another one"}).status_code == 200
    assert a.get("/api/spools").status_code == 200 and b.get("/api/spools").status_code == 401
    assert login(b).status_code == 403 and login(b, "another one").status_code == 200


def test_codes(two):
    a, b = two
    setup(a)
    assert a.post("/api/auth/codes/start", json={"password": "nope nope"}).status_code == 403
    s = a.post("/api/auth/codes/start", json={"password": PW}).json()
    assert s["qr"].startswith("data:image/png")
    assert login(b).json() == {"ok": True}                      # not on until confirmed
    b.cookies.clear()
    used = current(s["secret"])
    recovery = a.post("/api/auth/codes/confirm", json={"code": used}).json()["recovery"]
    assert len(recovery) == 8
    assert login(b).json() == {"ok": False, "need_code": True} and b.get("/api/spools").status_code == 401
    assert login(b, code=used).status_code == 403               # a code works once
    assert login(b, code=current(s["secret"], 1)).json() == {"ok": True}
    assert login(b, code=recovery[0].upper()).json() == {"ok": True}
    assert login(b, code=recovery[0]).status_code == 403
    assert a.get("/api/auth/me").json()["recovery_left"] == 7
    assert a.post("/api/auth/codes/off", json={"password": PW}).status_code == 200
    assert login(b).json() == {"ok": True}


def test_users(two):
    a, b = two
    setup(a)
    add = {"password": PW, "user": "guest", "new": "guest password"}
    assert a.post("/api/auth/users/add", json={**add, "password": "wrong one"}).status_code == 403
    assert a.post("/api/auth/users/add", json=add).status_code == 200
    assert a.post("/api/auth/users/add", json={**add, "user": "Guest"}).status_code == 409
    assert a.post("/api/auth/users/add", json={**add, "user": "<b>"}).status_code == 400
    assert login(b, "guest password", user="guest").status_code == 200
    assert a.post("/api/auth/users/remove", json={"password": PW, "user": "mark"}).status_code == 400
    assert a.post("/api/auth/users/remove", json={"password": PW, "user": "guest"}).status_code == 200
    assert b.get("/api/spools").status_code == 401


def test_waits_after_wrong_tries_and_expiry(tmp_path):
    t = [1_000_000.0]
    auth = A.Auth(tmp_path, now=lambda: t[0])
    auth.add_user("mark", PW, first=True)
    for _ in range(5):
        with pytest.raises(A.AuthError, match="Wrong"):
            auth.sign_in("mark", "wrong")
    with pytest.raises(A.AuthError, match="Too many"):
        auth.sign_in("Mark", PW)
    t[0] += 16
    kept, short = auth.sign_in("mark", PW, keep=True), auth.sign_in("mark", PW)
    t[0] += 2 * 86400
    assert auth.session(kept) == ("mark", True) and auth.session(kept) == ("mark", False)
    assert auth.session(short) == (None, False)
    t[0] += A.KEEP + 1
    assert auth.session(kept) == (None, False)
    assert (tmp_path / "auth.db").stat().st_mode & 0o077 == 0
    assert PW.encode() not in (tmp_path / "auth.db").read_bytes()


def test_rescue(tmp_path):
    auth = A.Auth(tmp_path)
    assert "off" in A.rescue(auth)
    auth.add_user("mark", PW)
    token = auth.new_session("mark", True)
    A.rescue(auth, ask=lambda _: "1", ask_password=lambda _: "a new password")
    assert auth.session(token) == (None, False) and auth.sign_in("mark", "a new password")
    answers = iter(["3", "OFF"])
    A.rescue(auth, ask=lambda _: next(answers))
    assert not auth.enabled

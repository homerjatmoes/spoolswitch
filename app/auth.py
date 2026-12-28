"""Users, sign-in and optional authenticator codes.

Off until the first user is made. Then every page and every change needs a signed-in device, except the read-only
lists in OPEN_READS, which the OrcaSlicer plugin and the Thingport tools fetch without signing in.

Locked out? On the server:  docker exec -it spoolswitch python -m app.auth
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import os
import re
import secrets
import sqlite3
import struct
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

COOKIE = "spoolswitch_session"
OPEN_READS = {"/health", "/api/state", "/api/orca/slots", "/api/export/spools"}      # GET only
OPEN_PAGES = {"/login", "/favicon.ico", "/api/auth/me"}                              # GET only
OPEN_POSTS = {"/api/auth/login", "/api/auth/logout", "/api/auth/setup"}
KEEP = 180 * 86400         # a device that is kept signed in: from its last use
SHORT = 24 * 3600          # one that isn't: at most this, and until the browser closes
MIN_PASSWORD = 8
RECOVERY_CODES = 8
FREE_TRIES, MAX_WAIT = 5, 300
_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}
_hashing = threading.BoundedSemaphore(2)       # 32 MB each


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def is_open(method: str, path: str) -> bool:
    if method in ("GET", "HEAD"):
        return path in OPEN_READS or path in OPEN_PAGES or path.startswith("/static/")
    return method == "POST" and path in OPEN_POSTS


# ---- passwords and codes ---------------------------------------------------------------------------
def _scrypt(password: str, salt: bytes) -> bytes:
    with _hashing:
        return hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"{salt.hex()}${_scrypt(password, salt).hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)).hex(), digest)


_NOBODY = f"{'00' * 16}${'00' * 32}"           # checked for unknown names, so they take as long as known ones


def totp(secret: str, step: int) -> str:
    """The RFC 6238 code (SHA-1, 6 digits, 30 seconds), which every authenticator app supports."""
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    at = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[at:at + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_step(secret: str, code: str, now: float) -> int | None:
    """The 30-second step a code belongs to; one step either way is allowed for clocks that differ."""
    step = int(now // 30)
    return next((s for s in (step, step - 1, step + 1) if hmac.compare_digest(totp(secret, s), code)), None)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _qr(uri: str) -> str:
    import qrcode

    out = io.BytesIO()
    qrcode.make(uri, box_size=6, border=3).save(out, format="PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


class Auth:
    def __init__(self, data_dir: Path, now=time.time) -> None:
        self.now = now
        self.path = data_dir / "auth.db"
        data_dir.mkdir(parents=True, exist_ok=True)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        self._fails: dict[str, tuple[int, float]] = {}         # user name -> failures, time of the last
        self._one = threading.RLock()                          # one password at a time, so tries can't overlap
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY COLLATE NOCASE, password TEXT NOT NULL,
                    totp TEXT, totp_new TEXT, last_step INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS recovery(user TEXT NOT NULL COLLATE NOCASE, code TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user TEXT NOT NULL COLLATE NOCASE,
                    keep INTEGER NOT NULL, expires REAL NOT NULL);""")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    # ---- users
    @property
    def enabled(self) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def users(self) -> list[str]:
        with self._db() as db:
            return [r["name"] for r in db.execute("SELECT name FROM users ORDER BY name")]

    def _user(self, name: str) -> sqlite3.Row | None:
        with self._db() as db:
            return db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()

    @staticmethod
    def _valid(password: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise AuthError(f"Use at least {MIN_PASSWORD} characters for the password")
        if len(password) > 200:
            raise AuthError("Use at most 200 characters for the password")

    def add_user(self, name: str, password: str, first: bool = False) -> str:
        name = name.strip()
        if not re.fullmatch(r"[\w.@-]{1,40}", name):
            raise AuthError("Use 1 to 40 letters, digits, dots or dashes for the user name")
        self._valid(password)
        hashed = hash_password(password)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if first and db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise AuthError("There is a user already. Sign in first.", 409)
            try:
                db.execute("INSERT INTO users(name, password) VALUES(?,?)", (name, hashed))
            except sqlite3.IntegrityError:
                raise AuthError(f"There is a user {name} already", 409)
        return name

    def remove_user(self, name: str) -> None:
        with self._db() as db:
            if not db.execute("DELETE FROM users WHERE name=?", (name,)).rowcount:
                raise AuthError(f"There is no user {name}", 404)
            db.execute("DELETE FROM recovery WHERE user=?", (name,))
            db.execute("DELETE FROM sessions WHERE user=?", (name,))

    def set_password(self, name: str, password: str, keep_session: str = "") -> None:
        """Change a password. Every other device is signed out."""
        self._valid(password)
        hashed = hash_password(password)
        with self._db() as db:
            if not db.execute("UPDATE users SET password=? WHERE name=?", (hashed, name)).rowcount:
                raise AuthError(f"There is no user {name}", 404)
            db.execute("DELETE FROM sessions WHERE user=? AND token<>?", (name, _digest(keep_session)))

    # ---- wrong passwords: after five, wait longer and longer
    def _check_wait(self, name: str) -> None:
        count, last = self._fails.get(name.lower(), (0, 0.0))
        wait = min(MAX_WAIT, 15 * 2 ** (count - FREE_TRIES)) if count >= FREE_TRIES else 0
        left = int(last + wait - self.now())
        if left > 0:
            raise AuthError(f"Too many wrong tries. Try again in {left + 1} seconds.", 429)

    def _failed(self, name: str) -> None:
        if len(self._fails) > 1000:
            self._fails = {k: v for k, v in self._fails.items() if self.now() - v[1] < MAX_WAIT}
        count, _ = self._fails.get(name.lower(), (0, 0.0))
        self._fails[name.lower()] = (min(count + 1, 30), self.now())

    def verify(self, name: str, password: str) -> None:
        """Ask a signed-in user's password again."""
        with self._one:
            self._password(name, password)
            self._fails.pop(name.lower(), None)

    def _password(self, name: str, password: str) -> sqlite3.Row:
        self._check_wait(name)
        user = self._user(name)
        if not check_password(password[:200], user["password"] if user else _NOBODY) or not user:
            self._failed(name)
            raise AuthError("Wrong user name or password", 403)
        return user

    # ---- signing in
    def sign_in(self, name: str, password: str, code: str = "", keep: bool = False) -> str | None:
        """A session token, or None when the password is right but a code is still needed."""
        name = name.strip()[:40]
        with self._one:
            user = self._password(name, password)
            if user["totp"]:
                if not code.strip():
                    return None
                if not self._use_code(user, code):
                    self._failed(name)
                    raise AuthError("That code isn't right. Codes change every 30 seconds.", 403)
            self._fails.pop(name.lower(), None)
        return self.new_session(user["name"], keep)

    def _use_code(self, user: sqlite3.Row, code: str) -> bool:
        """Each code works once, an app's code as well as a recovery code."""
        code = re.sub(r"[\s-]", "", code).lower()
        with self._db() as db:
            if re.fullmatch(r"[0-9]{6}", code):
                step = totp_step(user["totp"], code, self.now())
                return step is not None and bool(db.execute(
                    "UPDATE users SET last_step=? WHERE name=? AND last_step<?", (step, user["name"], step)).rowcount)
            return bool(db.execute("DELETE FROM recovery WHERE user=? AND code=?", (user["name"], _digest(code))).rowcount)

    def new_session(self, name: str, keep: bool) -> str:
        token = secrets.token_urlsafe(32)
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE expires<?", (self.now(),))
            db.execute("INSERT INTO sessions VALUES(?,?,?,?)",
                       (_digest(token), name, int(keep), self.now() + (KEEP if keep else SHORT)))
        return token

    def session(self, token: str | None) -> tuple[str | None, bool]:
        """(user, whether the cookie should be sent again because the session was just extended)"""
        if not token:
            return None, False
        with self._db() as db:
            s = db.execute("SELECT * FROM sessions WHERE token=? AND expires>?", (_digest(token), self.now())).fetchone()
            if not s:
                return None, False
            extend = bool(s["keep"]) and s["expires"] < self.now() + KEEP - 86400
            if extend:
                db.execute("UPDATE sessions SET expires=? WHERE token=?", (self.now() + KEEP, s["token"]))
            return s["user"], extend

    def sign_out(self, token: str | None) -> None:
        with self._db() as db:
            db.execute("DELETE FROM sessions WHERE token=?", (_digest(token or ""),))

    # ---- authenticator codes
    def about(self, name: str) -> dict:
        user = self._user(name)
        with self._db() as db:
            left = db.execute("SELECT COUNT(*) FROM recovery WHERE user=?", (name,)).fetchone()[0]
        return {"user": user["name"], "codes": bool(user["totp"]), "recovery_left": left, "users": self.users()}

    def codes_start(self, name: str) -> dict:
        if self._user(name)["totp"]:
            raise AuthError("Codes are on already", 409)
        secret = base64.b32encode(secrets.token_bytes(20)).decode()
        with self._db() as db:
            db.execute("UPDATE users SET totp_new=? WHERE name=?", (secret, name))
        uri = f"otpauth://totp/{quote(f'SpoolSwitch:{name}')}?secret={secret}&issuer=SpoolSwitch"
        return {"secret": " ".join(secret[i:i + 4] for i in range(0, 32, 4)), "qr": _qr(uri), "uri": uri}

    def codes_confirm(self, name: str, code: str) -> list[str]:
        """Turn codes on once the app shows the right one. Returns the recovery codes, which are never shown again."""
        user = self._user(name)
        if user["totp"] or not user["totp_new"]:
            raise AuthError("Start again: turn the codes on first", 409)
        step = totp_step(user["totp_new"], re.sub(r"\s", "", code), self.now())
        if step is None:
            raise AuthError("That code isn't right. Check that the phone's clock is set automatically.")
        fresh = [secrets.token_hex(5) for _ in range(RECOVERY_CODES)]
        with self._db() as db:
            db.execute("UPDATE users SET totp=totp_new, totp_new=NULL, last_step=? WHERE name=?", (step, name))
            db.execute("DELETE FROM recovery WHERE user=?", (name,))
            db.executemany("INSERT INTO recovery VALUES(?,?)", [(name, _digest(c)) for c in fresh])
        return [f"{c[:5]}-{c[5:]}" for c in fresh]

    def codes_off(self, name: str) -> None:
        with self._db() as db:
            db.execute("UPDATE users SET totp=NULL, totp_new=NULL WHERE name=?", (name,))
            db.execute("DELETE FROM recovery WHERE user=?", (name,))

    def turn_off(self) -> None:
        """Remove every user: SpoolSwitch is open again, as before the first one was made."""
        with self._db() as db:
            for table in ("users", "recovery", "sessions"):
                db.execute(f"DELETE FROM {table}")


# ---- for a locked-out user, on the server --------------------------------------------------------------
def rescue(auth: Auth, ask=input, ask_password=None) -> str:
    if ask_password is None:
        from getpass import getpass as ask_password
    names = auth.users()
    if not names:
        return "The login is off: there are no users."
    print("Users: " + ", ".join(names))
    print("1  Set a new password\n2  Turn a user's authenticator codes off\n3  Turn the login off (removes every user)")
    choice = ask("Choose 1, 2 or 3: ").strip()
    if choice == "3":
        if ask("Type OFF to confirm: ").strip().upper() != "OFF":
            return "Nothing changed."
        auth.turn_off()
        return "The login is off. Make a new user on the Account page to turn it on again."
    if choice not in ("1", "2"):
        return "Nothing changed."
    name = names[0] if len(names) == 1 else ask("User name: ").strip()
    if name.lower() not in [n.lower() for n in names]:
        return f"There is no user {name}."
    if choice == "2":
        auth.codes_off(name)
        return f"Authenticator codes are off for {name}."
    auth.set_password(name, ask_password("New password (not shown while you type): "))
    return f"The password of {name} is changed, and every device is signed out."


if __name__ == "__main__":  # pragma: no cover
    try:
        print(rescue(Auth(Path(os.environ.get("DATA_DIR", "/data")))))
    except AuthError as exc:
        print(exc)

"""S3 access keys, AWS Signature Version 4 verification and the ``aws-chunked`` upload encoding.

Keys live in ``<data dir>/s3keys.json`` (mode 0600). SigV4 needs the raw secret on the server (it is an HMAC key,
not a password), so secrets cannot be hashed; they are shown once, when the key is created, and never again.
One more key can come from the environment (``ARK_S3_ACCESS_KEY`` / ``ARK_S3_SECRET_KEY``), which survives
redeploys on hosts with an ephemeral disk.

Supported: header authentication and presigned URLs (``X-Amz-*`` query), signed / unsigned payloads, and the
streaming bodies modern SDKs send (``STREAMING-AWS4-HMAC-SHA256-PAYLOAD[-TRAILER]``,
``STREAMING-UNSIGNED-PAYLOAD-TRAILER``) with chunk and trailer signatures checked.
"""
import calendar
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from functools import lru_cache
from urllib.parse import quote, unquote, unquote_plus

from . import config

ALGO = "AWS4-HMAC-SHA256"
EMPTY_SHA = hashlib.sha256(b"").hexdigest()
UNSIGNED = "UNSIGNED-PAYLOAD"
STREAMING = ("STREAMING-AWS4-HMAC-SHA256-PAYLOAD", "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER",
             "STREAMING-UNSIGNED-PAYLOAD-TRAILER")
MAX_SKEW = 900
MAX_EXPIRES = 7 * 24 * 3600
_AUTH_RE = re.compile(r"AWS4-HMAC-SHA256\s+Credential=([^,\s]+),\s*SignedHeaders=([^,\s]+),\s*Signature=([0-9a-fA-F]{64})")


class AuthError(Exception):
    def __init__(self, code, message, status=403):
        super().__init__(message)
        self.code, self.status = code, status


# ------------------------------------------------------------------------------------------------- keys
_lock = threading.Lock()
_cache = {"mtime": None, "keys": {}}


def _path():
    return config.DATA_DIR / "s3keys.json"


def _truthy(v):
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def env_key():
    ak, sk = os.environ.get("ARK_S3_ACCESS_KEY", "").strip(), os.environ.get("ARK_S3_SECRET_KEY", "").strip()
    if not ak or not sk:
        return None
    return {"id": ak, "secret": sk, "label": "environment", "readonly": _truthy(os.environ.get("ARK_S3_READONLY")),
            "buckets": [b for b in re.split(r"[,\s]+", os.environ.get("ARK_S3_BUCKETS", "")) if b], "created": 0, "env": True}


def _file_keys():
    p = _path()
    try:
        st = os.stat(p)
    except OSError:
        return {}
    with _lock:
        if _cache["mtime"] != st.st_mtime_ns:
            try:
                data = json.loads(p.read_text("utf-8"))
            except (OSError, ValueError):
                data = {}
            _cache["keys"] = data if isinstance(data, dict) else {}
            _cache["mtime"] = st.st_mtime_ns
        return _cache["keys"]


def lookup(akid):
    e = env_key()
    if e and hmac.compare_digest(e["id"].encode(), akid.encode()):
        return e
    rec = _file_keys().get(akid)
    return dict(rec, id=akid) if rec else None


def _save(keys):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    p = _path()
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(keys, indent=1))
    os.replace(tmp, p)
    with _lock:
        _cache["mtime"] = None


def public_keys():
    """Keys for the UI. Secrets are never included."""
    out = []
    e = env_key()
    if e:
        out.append({k: e[k] for k in ("id", "label", "readonly", "buckets", "created", "env")})
    for akid, rec in sorted(_file_keys().items(), key=lambda kv: kv[1].get("created", 0)):
        out.append({"id": akid, "label": rec.get("label", ""), "readonly": bool(rec.get("readonly")),
                    "buckets": list(rec.get("buckets", [])), "created": rec.get("created", 0), "env": False})
    return out


def create_key(label="", readonly=False, buckets=()):
    label = (label or "").strip()[:80]
    buckets = sorted({b.strip() for b in buckets if b and b.strip()})
    with _lock:
        _cache["mtime"] = None
    keys = dict(_file_keys())
    if len(keys) >= 100:
        raise ValueError("Too many access keys (100 max). Delete some first.")
    akid = "ARK" + "".join(secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") for _ in range(17))
    secret = secrets.token_urlsafe(30)
    keys[akid] = {"secret": secret, "label": label, "readonly": bool(readonly), "buckets": buckets, "created": int(time.time())}
    _save(keys)
    return {"id": akid, "secret": secret, "label": label, "readonly": bool(readonly), "buckets": buckets, "created": keys[akid]["created"]}


def delete_key(akid):
    keys = dict(_file_keys())
    if akid not in keys:
        return False
    del keys[akid]
    _save(keys)
    return True


class Principal:
    def __init__(self, rec):
        self.id, self.label = rec["id"], rec.get("label", "")
        self.readonly, self.buckets = bool(rec.get("readonly")), set(rec.get("buckets") or ())

    def can(self, bucket, write=False):
        if write and self.readonly:
            return False
        return not self.buckets or bucket in self.buckets

    @property
    def scoped(self):
        return bool(self.buckets)


# ------------------------------------------------------------------------------------------------- SigV4
@lru_cache(maxsize=256)
def _signing_key(secret, date, region):
    k = hmac.new(("AWS4" + secret).encode(), date.encode(), hashlib.sha256).digest()
    for part in (region, "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    return k


def _hmac_hex(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()


def canonical_query(qs, drop=()):
    pairs = []
    for part in (qs or b"").decode("latin-1").split("&"):
        if not part:
            continue
        k, _, v = part.partition("=")
        k, v = unquote_plus(k), unquote_plus(v)
        if k in drop:
            continue
        pairs.append((quote(k, safe="-_.~"), quote(v, safe="-_.~")))
    pairs.sort()
    return "&".join(f"{k}={v}" for k, v in pairs)


def parse_query(qs):
    out = {}
    for part in (qs or b"").decode("latin-1").split("&"):
        if part:
            k, _, v = part.partition("=")
            out.setdefault(unquote_plus(k), unquote_plus(v))
    return out


def _parse_amz_date(s):
    try:
        return calendar.timegm(time.strptime(s, "%Y%m%dT%H%M%SZ"))
    except ValueError:
        raise AuthError("AccessDenied", "Invalid date in the request", 403) from None


class Auth:
    """The result of a successful signature check."""

    def __init__(self, principal, key, seed, amzdate, scope, payload_hash, presigned):
        self.principal, self.key, self.seed = principal, key, seed
        self.amzdate, self.scope, self.payload_hash, self.presigned = amzdate, scope, payload_hash, presigned


def authenticate(method, raw_path, query_string, headers, hosts):
    """Verify the request signature. `headers` is a list of (lowercase name, value); `hosts` the Host values to try
    (the one received, and X-Forwarded-Host when a proxy rewrote it). Raises AuthError; returns Auth."""
    hmap = {}
    for k, v in headers:
        hmap.setdefault(k, []).append(v)
    query = parse_query(query_string)
    presigned = "X-Amz-Algorithm" in query
    if presigned:
        if query.get("X-Amz-Algorithm") != ALGO:
            raise AuthError("InvalidRequest", "Unsupported signature algorithm", 400)
        try:
            cred, signed, sig = query["X-Amz-Credential"], query["X-Amz-SignedHeaders"], query["X-Amz-Signature"]
            amzdate, expires = query["X-Amz-Date"], int(query.get("X-Amz-Expires", "3600"))
        except (KeyError, ValueError):
            raise AuthError("AuthorizationQueryParametersError", "Query-string authentication is malformed", 400) from None
        if not 1 <= expires <= MAX_EXPIRES:
            raise AuthError("AuthorizationQueryParametersError", "X-Amz-Expires must be between 1 and 604800 seconds", 400)
        t = _parse_amz_date(amzdate)
        if time.time() < t - MAX_SKEW:
            raise AuthError("AccessDenied", "Request is not valid yet")
        if time.time() > t + expires:
            raise AuthError("AccessDenied", "Request has expired")
        payload = query.get("X-Amz-Content-Sha256") or UNSIGNED
        drop = ("X-Amz-Signature",)
    else:
        auth = (hmap.get("authorization") or [""])[0]
        if auth.startswith("AWS ") or auth.startswith("AWS:"):
            raise AuthError("InvalidRequest", "Signature Version 2 is not supported; use Signature Version 4", 400)
        m = _AUTH_RE.match(auth)
        if not m:
            raise AuthError("AuthorizationHeaderMalformed", "The Authorization header is malformed", 400)
        cred, signed, sig = m.group(1), m.group(2), m.group(3).lower()
        amzdate = (hmap.get("x-amz-date") or [""])[0]
        if not amzdate:
            raise AuthError("AccessDenied", "Missing x-amz-date header")
        t = _parse_amz_date(amzdate)
        if abs(time.time() - t) > MAX_SKEW:
            raise AuthError("RequestTimeTooSkewed", "The difference between the request time and the server's time is too large")
        payload = (hmap.get("x-amz-content-sha256") or [""])[0]
        if not payload:
            raise AuthError("InvalidRequest", "Missing required header for this request: x-amz-content-sha256", 400)
        drop = ()
    parts = cred.split("/")
    if len(parts) != 5 or parts[4] != "aws4_request" or parts[3] != "s3":
        raise AuthError("AuthorizationHeaderMalformed", "The credential is malformed (expected <key>/<date>/<region>/s3/aws4_request)", 400)
    akid, date, region = parts[0], parts[1], parts[2]
    if not amzdate.startswith(date):
        raise AuthError("AuthorizationHeaderMalformed", "The credential date does not match x-amz-date", 400)
    rec = lookup(akid)
    if not rec:
        raise AuthError("InvalidAccessKeyId", "The access key ID you provided does not exist")
    names = [n for n in signed.split(";") if n]
    uri = quote(unquote(raw_path or "/"), safe="/~") or "/"
    cquery = canonical_query(query_string, drop)
    scope = f"{date}/{region}/s3/aws4_request"
    key = _signing_key(rec["secret"], date, region)
    for host in hosts or [None]:
        lines = []
        for n in names:
            vals = hmap.get(n)
            if n == "host" and host is not None:
                vals = [host]
            if vals is None:
                raise AuthError("AccessDenied", f"Signed header '{n}' is missing from the request")
            lines.append(f"{n}:{','.join(' '.join(v.split()) for v in vals)}\n")
        creq = "\n".join([method, uri, cquery, "".join(lines), signed, payload])
        sts = f"{ALGO}\n{amzdate}\n{scope}\n{hashlib.sha256(creq.encode()).hexdigest()}"
        if hmac.compare_digest(_hmac_hex(key, sts), sig):
            return Auth(Principal(rec), key, sig, amzdate, scope, payload, presigned)
    raise AuthError("SignatureDoesNotMatch", "The request signature we calculated does not match the signature you provided. "
                    "Check your secret key, region and endpoint (path-style addressing).")


# ------------------------------------------------------------------------------------------------- aws-chunked
class ChunkedBody:
    """Decodes an ``aws-chunked`` request body, verifying chunk and trailer signatures when the payload is signed.

    ``async for data in body.iter(stream)`` yields the plain bytes; afterwards ``trailers`` holds trailing headers
    (e.g. ``x-amz-checksum-crc32``) and ``size`` the number of decoded bytes."""

    def __init__(self, auth):
        self.auth = auth
        self.mode = auth.payload_hash
        self.signed = self.mode != "STREAMING-UNSIGNED-PAYLOAD-TRAILER"
        self.trailers = {}
        self.size = 0

    def _chunk_sig(self, prev, digest):
        a = self.auth
        return _hmac_hex(a.key, f"{ALGO}-PAYLOAD\n{a.amzdate}\n{a.scope}\n{prev}\n{EMPTY_SHA}\n{digest}")

    async def iter(self, stream):
        buf = bytearray()
        it = stream.__aiter__()
        prev = self.auth.seed

        def bad(msg="The aws-chunked body is malformed"):
            return AuthError("InvalidRequest", msg, 400)

        async def fill():
            try:
                buf.extend(await it.__anext__())
                return True
            except StopAsyncIteration:
                return False

        async def line():
            while True:
                i = buf.find(b"\r\n")
                if i >= 0:
                    out = bytes(buf[:i])
                    del buf[:i + 2]
                    return out
                if len(buf) > 8192:
                    raise bad()
                if not await fill():
                    raise AuthError("IncompleteBody", "The request body ended before the last chunk", 400)

        while True:
            head = (await line()).decode("latin-1")
            size_s, _, ext = head.partition(";")
            try:
                size = int(size_s.strip(), 16)
            except ValueError:
                raise bad() from None
            sig = ""
            if self.signed:
                m = re.fullmatch(r"\s*chunk-signature=([0-9a-fA-F]{64})\s*", ext)
                if not m:
                    raise bad("Missing chunk signature")
                sig = m.group(1).lower()
            h = hashlib.sha256() if self.signed else None
            left = size
            while left:
                if not buf and not await fill():
                    raise AuthError("IncompleteBody", "The request body ended before the last chunk", 400)
                take = bytes(buf[:left])
                del buf[:len(take)]
                left -= len(take)
                if h:
                    h.update(take)
                self.size += len(take)
                yield take
            if self.signed:
                want = self._chunk_sig(prev, h.hexdigest())
                if not hmac.compare_digest(want, sig):
                    raise AuthError("SignatureDoesNotMatch", "The chunk signature we calculated does not match the signature you provided")
                prev = sig
            if size:
                if await line():
                    raise bad()
                continue
            # last chunk: optional trailers, then an empty line
            raw = []
            while True:
                t = (await line()).decode("latin-1")
                if not t:
                    break
                name, _, value = t.partition(":")
                raw.append((name.strip().lower(), value.strip()))
            tsig = None
            for name, value in raw:
                if name == "x-amz-trailer-signature":
                    tsig = value.lower()
                else:
                    self.trailers[name] = value
            if self.mode == "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER":
                canon = "".join(f"{n}:{v}\n" for n, v in raw if n != "x-amz-trailer-signature")
                a = self.auth
                want = _hmac_hex(a.key, f"{ALGO}-TRAILER\n{a.amzdate}\n{a.scope}\n{prev}\n{hashlib.sha256(canon.encode()).hexdigest()}")
                if not tsig or not hmac.compare_digest(want, tsig):
                    raise AuthError("SignatureDoesNotMatch", "The trailer signature we calculated does not match the signature you provided")
            return

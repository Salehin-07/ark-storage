"""An S3-compatible API on top of the Ark Storage virtual file system.

Mapping: a *bucket* is a top-level folder, an *object key* is the path below it (``photos/2024/a.jpg`` is the file
``/<bucket>/photos/2024/a.jpg``). Objects are therefore ordinary files: they show up in the web file browser, are
encrypted / split into pieces / pushed to GitHub exactly like files uploaded there, and files you upload in the
browser are visible to S3 clients.

Requests are recognised by their AWS signature (``Authorization: AWS4-HMAC-SHA256 ...`` or ``X-Amz-Algorithm`` in
the query for presigned URLs), so path-style addressing works on the site's own root: use ``https://<host>`` as the
endpoint. Set ``s3_domain`` to also accept virtual-hosted style (``<bucket>.<domain>``).

Implemented: ListBuckets, CreateBucket, DeleteBucket, HeadBucket, GetBucketLocation, ListObjects (v1 and v2, prefix,
delimiter, pagination), PutObject (streaming, aws-chunked, checksums), GetObject (ranges, conditionals), HeadObject,
DeleteObject, DeleteObjects, CopyObject (no data is copied: the stored pieces are shared), multipart uploads
(Create / UploadPart / UploadPartCopy / Complete / Abort / ListParts / ListMultipartUploads), presigned URLs, CORS.
Not implemented (answered honestly, never faked): versioning, object lock, lifecycle, replication, SSE-C / KMS headers,
Select, ACL/policy writes (reads return the owner's full control), user metadata (``x-amz-meta-*`` is not stored).
"""
import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import re
import secrets
import shutil
import time
import xml.etree.ElementTree as ET
import zlib
from bisect import bisect_left, bisect_right
from email.utils import formatdate, parsedate_to_datetime
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape

import anyio
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from . import aio, config, crypto, s3auth, vfs
from .gh import GitHubError
from .store import Ingest
from .vfs import VfsError

log = logging.getLogger("ark.s3")
NS = "http://s3.amazonaws.com/doc/2006-03-01/"
SMALL = 8 * 1024 * 1024            # objects up to this size are committed together with other small writes
BLOCK = 1 << 20
EMPTY_MD5 = hashlib.md5(b"").hexdigest()
MAX_XML = 8 * 1024 * 1024
MAX_PARTS = 10000
CORS_EXPOSE = "ETag, x-amz-request-id, x-amz-id-2, Content-Range, Content-Length, Last-Modified, x-amz-version-id"
SUBRESOURCES_501 = {"versioning-put", "object-lock", "select", "restore", "torrent", "legal-hold", "retention", "replication",
                    "analytics", "inventory", "metrics", "intelligent-tiering", "accelerate", "requestPayment", "logging",
                    "notification", "website", "ownershipControls", "publicAccessBlock"}
_HEX64 = re.compile(r"[0-9a-f]{64}")


# ------------------------------------------------------------------------------------------------- errors and XML
class S3Error(Exception):
    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra


def no_bucket(b):
    return S3Error(404, "NoSuchBucket", "The specified bucket does not exist", BucketName=b)


def no_key(k):
    return S3Error(404, "NoSuchKey", "The specified key does not exist.", Key=k)


def from_vfs(e):
    st = getattr(e, "status", 400)
    if st == 404:
        return S3Error(404, "NoSuchKey", str(e))
    if st == 409:
        return S3Error(409, "KeyConflict", str(e))
    if st == 413:
        return S3Error(400, "EntityTooLarge", str(e))
    if st in (502, 503):
        return S3Error(503, "ServiceUnavailable", f"GitHub is not reachable right now: {e}")
    if st == 423:
        return S3Error(500, "InternalError", f"{e}")
    if st == 507:
        return S3Error(507, "InternalError", str(e))
    if st < 500:
        return S3Error(400, "InvalidRequest", str(e))
    return S3Error(500, "InternalError", str(e))


def _t(name, value):
    return f"<{name}>{escape(str(value))}</{name}>"


def xml_doc(root, inner=""):
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<{root} xmlns="{NS}">{inner}</{root}>'.encode()


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


def xresp(root, inner="", status=200, headers=None):
    return Response(xml_doc(root, inner), status_code=status, media_type="application/xml", headers=headers)


def _quiet(f):
    if not f.cancelled():
        f.exception()


def parse_xml(data):
    if len(data) > MAX_XML:
        raise S3Error(400, "EntityTooLarge", "The XML body is too large")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise S3Error(400, "MalformedXML", "The XML you provided was not well-formed or did not validate against our published schema") from None
    for el in root.iter():
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def after(prefix):
    """The smallest string greater than every string that starts with `prefix`."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


# ------------------------------------------------------------------------------------------------- body + checks
class Body:
    """The request body as plain bytes, plus the integrity checks S3 clients ask for (Content-MD5, x-amz-checksum-*,
    signed payload hash, announced length). Call ``finish()`` once everything is read and before committing."""

    def __init__(self, request, auth, headers):
        self.req, self.auth, self.h = request, auth, headers
        self.size = 0
        self.md5 = hashlib.md5()
        ph = auth.payload_hash
        self.sha256 = hashlib.sha256() if _HEX64.fullmatch(ph or "") else None
        self.chunked = s3auth.ChunkedBody(auth) if ph in s3auth.STREAMING else None
        announced = {n.strip().lower() for n in headers.get("x-amz-trailer", "").split(",") if n.strip()}
        announced |= {k for k in headers if k.startswith("x-amz-checksum-")}
        self.algos = {a.rsplit("-", 1)[-1] for a in announced}
        self.crc = 0
        self.sha1 = hashlib.sha1() if "sha1" in self.algos else None
        self.sha256c = hashlib.sha256() if "sha256" in self.algos else None
        dec, cl = headers.get("x-amz-decoded-content-length"), headers.get("content-length")
        try:
            self.expected = int(dec) if dec else (int(cl) if cl is not None and not self.chunked else None)
        except ValueError:
            raise S3Error(400, "InvalidArgument", "Content-Length is not a number") from None

    async def blocks(self):
        stream = self.req.stream()
        src = self.chunked.iter(stream) if self.chunked else stream
        async for blk in src:
            if not blk:
                continue
            self.size += len(blk)
            self.md5.update(blk)
            if self.sha256:
                self.sha256.update(blk)
            if "crc32" in self.algos:
                self.crc = zlib.crc32(blk, self.crc)
            if self.sha1:
                self.sha1.update(blk)
            if self.sha256c:
                self.sha256c.update(blk)
            yield blk

    async def read_all(self, limit):
        out = bytearray()
        async for blk in self.blocks():
            out += blk
            if len(out) > limit:
                raise S3Error(400, "EntityTooLarge", "The request body is too large")
        self.finish()
        return bytes(out)

    def finish(self):
        if self.expected is not None and self.size != self.expected:
            raise S3Error(400, "IncompleteBody", "You did not provide the number of bytes specified by the Content-Length HTTP header.")
        if self.sha256 and self.sha256.hexdigest() != self.auth.payload_hash:
            raise S3Error(400, "XAmzContentSHA256Mismatch", "The provided 'x-amz-content-sha256' header does not match what was computed.")
        cmd5 = self.h.get("content-md5")
        if cmd5:
            try:
                ok = base64.b64decode(cmd5, validate=True) == self.md5.digest()
            except ValueError:
                raise S3Error(400, "InvalidDigest", "The Content-MD5 you specified is not valid.") from None
            if not ok:
                raise S3Error(400, "BadDigest", "The Content-MD5 you specified did not match what we received.")
        trailers = self.chunked.trailers if self.chunked else {}
        got = {"crc32": base64.b64encode(self.crc.to_bytes(4, "big")).decode() if "crc32" in self.algos else None,
               "sha1": base64.b64encode(self.sha1.digest()).decode() if self.sha1 else None,
               "sha256": base64.b64encode(self.sha256c.digest()).decode() if self.sha256c else None}
        for algo, mine in got.items():
            if mine is None:
                continue
            want = self.h.get(f"x-amz-checksum-{algo}") or trailers.get(f"x-amz-checksum-{algo}")
            if want and want != mine:
                raise S3Error(400, "BadDigest", f"The {algo.upper()} you specified did not match the calculated checksum.")

    @property
    def etag(self):
        return self.md5.hexdigest()


class EtagCache:
    """S3 ETags are MD5s. They are computed while an object is uploaded and remembered by the content id of the stored
    blob, so renames and copies keep them. Objects this server never saw uploaded get a stable, MD5-shaped stand-in."""

    MAX = 200_000

    def __init__(self):
        self.d, self.dirty, self.loaded = {}, False, False

    def _path(self):
        return config.DATA_DIR / "s3-etags.json"

    def _load(self):
        self.loaded = True
        with contextlib.suppress(OSError, ValueError):
            self.d = json.loads(self._path().read_text("utf-8"))

    def get(self, sha):
        if not self.loaded:
            self._load()
        return self.d.get(sha) or hashlib.md5(b"ark:" + sha.encode()).hexdigest()

    def put(self, sha, etag):
        if not self.loaded:
            self._load()
        if self.d.get(sha) != etag:
            self.d.pop(sha, None)
            self.d[sha] = etag
            self.dirty = True
            while len(self.d) > self.MAX:
                self.d.pop(next(iter(self.d)))

    def save(self):
        if not self.dirty:
            return
        self.dirty = False
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            p = self._path()
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.d, separators=(",", ":")), "utf-8")
            tmp.replace(p)
        except OSError as e:
            self.dirty = True
            log.warning("could not save the ETag cache: %s", e)


class Batcher:
    """Writes that arrive while another commit is being pushed to GitHub are committed together, so a client that
    uploads many small files in parallel is not limited to one commit (a few seconds) per file."""

    MAX_ITEMS, MAX_BYTES = 100, 64 * 1024 * 1024

    def __init__(self, store):
        self.store, self.q, self.task = store, [], None

    async def submit(self, apply, size=0, label="S3 update"):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.add_done_callback(_quiet)
        self.q.append((apply, size, label, fut))
        if self.task is None or self.task.done():
            self.task = loop.create_task(self._run(), name="ark-s3-batch")
        return await fut

    async def _run(self):
        await asyncio.sleep(0.01)
        while self.q:
            batch, total = [], 0
            while self.q and len(batch) < self.MAX_ITEMS and (not batch or total + self.q[0][1] <= self.MAX_BYTES):
                it = self.q.pop(0)
                batch.append(it)
                total += it[1]
            await self._commit(batch)

    async def _try(self, batch):
        async with self.store.tx() as tx:
            for apply, _s, _l, _f in batch:
                await apply(tx)
            await self.store.commit(tx, batch[0][2] if len(batch) == 1 else f"S3: {len(batch)} changes")

    @staticmethod
    def _settle(fut, exc=None):
        if not fut.done():
            fut.set_exception(exc) if exc else fut.set_result(None)

    async def _commit(self, batch):
        try:
            await self._try(batch)
        except Exception as e:                                   # noqa: BLE001 - reported to every waiting request
            if len(batch) > 1 and isinstance(e, VfsError) and e.status in (400, 404, 409):
                for it in batch:                                 # one bad item must not sink the others
                    try:
                        await self._try([it])
                        self._settle(it[3])
                    except Exception as e2:                      # noqa: BLE001
                        self._settle(it[3], e2)
            else:
                for it in batch:
                    self._settle(it[3], e)
        else:
            for it in batch:
                self._settle(it[3])


class Ctx:
    __slots__ = ("request", "method", "bucket", "key", "query", "headers", "auth", "rid")

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)

    @property
    def who(self):
        return self.auth.principal


# ------------------------------------------------------------------------------------------------- the service
class S3Service:
    def __init__(self, store, mime_of, live_register=None, live_forget=None):
        self.store, self.mime_of = store, mime_of
        self.etags, self.batch = EtagCache(), Batcher(store)
        self.started = int(time.time())
        self._lists = {}
        self._register, self._forget = live_register or (lambda *a: None), live_forget or (lambda *a: None)

    # -- routing ----------------------------------------------------------------------------------
    @staticmethod
    def enabled():
        return bool(config.get("s3_enabled"))

    def wants(self, scope):
        """Does this request look like an S3 request (signed, or a CORS preflight for one)?"""
        h = {k: v for k, v in scope.get("headers", ())}
        auth = h.get(b"authorization", b"")
        if auth.startswith(b"AWS4-HMAC-SHA256") or auth.startswith(b"AWS "):
            return True
        qs = scope.get("query_string", b"")
        if b"X-Amz-Algorithm=" in qs and not scope["path"].startswith(("/api/", "/static/")):
            return True
        if scope["method"] == "OPTIONS" and b"access-control-request-method" in h:
            ach = h.get(b"access-control-request-headers", b"").lower()
            return b"x-amz" in ach or b"authorization" in ach or b"X-Amz-Algorithm=" in qs
        return False

    def locate(self, path, host):
        dom = (config.get("s3_domain") or "").lower().strip(".")
        h = (host or "").split(":")[0].lower()
        if dom and h.endswith("." + dom):
            return h[:-len(dom) - 1], path[1:]
        bucket, _, key = path.lstrip("/").partition("/")
        return bucket, key

    @staticmethod
    async def settle(request, tracked, state, resp):
        """A response went out while part of the request body is still unread. On a keep-alive connection those
        bytes would be parsed as the next request, so read a small leftover, and close the connection otherwise."""
        try:
            small = int(request.headers.get("content-length", "0")) <= (1 << 20)
        except ValueError:
            small = False
        if small and "expect" not in request.headers:
            async def drain():
                while not state["done"]:
                    await tracked()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(drain(), 5)
            if state["done"]:
                return
        resp.headers["Connection"] = "close"

    async def serve(self, scope, receive, send):
        state = {"done": False}

        async def tracked():
            m = await receive()
            if m["type"] != "http.request" or not m.get("more_body", False):
                state["done"] = True
            return m
        request = Request(scope, tracked)
        rid = secrets.token_hex(8).upper()
        try:
            resp = await self.dispatch(request, rid)
        except S3Error as e:
            resp = self.error(e, request, rid)
        except s3auth.AuthError as e:
            resp = self.error(S3Error(e.status, e.code, str(e)), request, rid)
        except VfsError as e:
            resp = self.error(from_vfs(e), request, rid)
        except GitHubError as e:
            resp = self.error(S3Error(503, "ServiceUnavailable", str(e)), request, rid)
        except crypto.CryptoError as e:
            resp = self.error(S3Error(500, "InternalError", str(e)), request, rid)
        except Exception:                                        # noqa: BLE001
            log.exception("S3 request failed")
            resp = self.error(S3Error(500, "InternalError", "We encountered an internal error. Please try again."), request, rid)
        if not state["done"]:
            await self.settle(request, tracked, state, resp)
        resp.headers["x-amz-request-id"] = rid
        resp.headers["x-amz-id-2"] = rid
        resp.headers["Server"] = "ArkStorage"
        self.cors(request, resp)
        await resp(scope, receive, send)

    def error(self, e, request, rid):
        body = "".join(_t(k, v) for k, v in e.extra.items())
        xml = (f'<?xml version="1.0" encoding="UTF-8"?>\n<Error>{_t("Code", e.code)}{_t("Message", e)}{body}'
               f'{_t("Resource", request.url.path)}{_t("RequestId", rid)}</Error>').encode()
        if request.method == "HEAD":
            return Response(status_code=e.status, headers={"x-amz-error-code": e.code})
        return Response(xml, status_code=e.status, media_type="application/xml")

    # -- CORS -------------------------------------------------------------------------------------
    def cors_origin(self, request):
        allowed = (config.get("s3_cors") or "").strip()
        origin = request.headers.get("origin")
        if not allowed or not origin:
            return None
        if allowed == "*":
            return "*"
        return origin if origin in {o for o in re.split(r"[,\s]+", allowed) if o} else None

    def cors(self, request, resp):
        o = self.cors_origin(request)
        if o:
            resp.headers["Access-Control-Allow-Origin"] = o
            resp.headers["Access-Control-Expose-Headers"] = CORS_EXPOSE
            if o != "*":
                resp.headers["Vary"] = "Origin"

    def preflight(self, request):
        o = self.cors_origin(request)
        if not o:
            return Response(status_code=403)
        return Response(status_code=200, headers={
            "Access-Control-Allow-Methods": "GET, PUT, POST, DELETE, HEAD",
            "Access-Control-Allow-Headers": request.headers.get("access-control-request-headers", "*"),
            "Access-Control-Max-Age": "3600"})

    # -- dispatch ---------------------------------------------------------------------------------
    async def dispatch(self, request, rid):
        if request.method == "OPTIONS":
            return self.preflight(request)
        if not self.enabled():
            raise S3Error(403, "AccessDenied", "The S3 API is turned off on this server. Enable it in Settings > S3 (or set ARK_S3=1).")
        scope = request.scope
        raw = scope.get("raw_path")
        raw_path = raw.decode("latin-1") if raw else quote(scope["path"])
        headers = [(k.decode("latin-1").lower(), v.decode("latin-1")) for k, v in scope["headers"]]
        host = request.headers.get("host", "")
        hosts = [host] + ([request.headers["x-forwarded-host"]] if request.headers.get("x-forwarded-host") else [])
        auth = await aio.run(s3auth.authenticate, request.method, raw_path, scope.get("query_string", b""), headers, hosts)
        bucket, key = self.locate(scope["path"], host)
        c = Ctx(request=request, method=request.method, bucket=bucket, key=key, query=s3auth.parse_query(scope.get("query_string", b"")),
                headers={k: v for k, v in headers}, auth=auth, rid=rid)
        if not bucket:
            if c.method != "GET":
                raise S3Error(405, "MethodNotAllowed", "The specified method is not allowed against this resource.")
            return await self.list_buckets(c)
        if not c.who.can(bucket):
            raise S3Error(403, "AccessDenied", "This access key is not allowed to use that bucket.")
        if not key:
            return await self.bucket_op(c)
        return await self.object_op(c)

    def need_write(self, c, bucket=None):
        if not c.who.can(bucket or c.bucket, write=True):
            raise S3Error(403, "AccessDenied", "This access key is read-only or not allowed to write to that bucket.")

    # -- helpers ----------------------------------------------------------------------------------
    @staticmethod
    def vbucket(name, create=False):
        if not name or name.startswith("."):
            raise S3Error(400, "InvalidBucketName", "The specified bucket is not valid.", BucketName=name)
        try:
            vfs.validate_name(name)
        except VfsError as e:
            raise S3Error(400, "InvalidBucketName", str(e), BucketName=name) from None
        if create and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", name):
            raise S3Error(400, "InvalidBucketName", "Bucket names must be 3-63 characters of lowercase letters, digits, dots and hyphens.", BucketName=name)
        return "/" + name

    @staticmethod
    def vkey(bucket, key):
        if len(key.encode()) > 1024:
            raise S3Error(400, "KeyTooLongError", "Your key is too long")
        marker = key.endswith("/")
        segs = (key[:-1] if marker else key).split("/")
        for s in segs:
            if s == "":
                raise S3Error(400, "InvalidArgument", "Ark Storage keys can't contain empty path segments ('//').")
            if s in (".", ".."):
                raise S3Error(400, "InvalidArgument", "Keys can't contain '.' or '..' path segments.")
            try:
                vfs.validate_name(s)
            except VfsError as e:
                raise S3Error(400, "InvalidArgument", f"Invalid key: {e}") from None
        return "/" + bucket + "/" + "/".join(segs), marker

    async def idx(self):
        return await self.store.refresh()

    async def bucket_node(self, bucket, idx=None):
        idx = idx or await self.idx()
        n = idx.files.get(self.vbucket(bucket))
        if not n or not n.is_dir:
            raise no_bucket(bucket)
        return n, idx

    def etag_of(self, n):
        return self.etags.get(n.sha)

    def mtime_of(self, n):
        return n.mtime or self.started

    def conflict_check(self, idx, vpath):
        n = idx.files.get(vpath)
        if n and n.is_dir:
            raise S3Error(409, "KeyConflict", "A folder with that name already exists; Ark Storage can't hold an object and a folder under the same name.")

    # -- service / bucket operations ---------------------------------------------------------------
    async def list_buckets(self, c):
        idx = await self.idx()
        names = sorted(n.name for n in idx.files.ls("/") if n.is_dir and not n.name.startswith("."))
        items = "".join(f"<Bucket>{_t('Name', n)}{_t('CreationDate', iso(self.started))}</Bucket>" for n in names if c.who.can(n))
        return xresp("ListAllMyBucketsResult", f"<Owner>{_t('ID', 'ark')}{_t('DisplayName', 'ark')}</Owner><Buckets>{items}</Buckets>")

    async def bucket_op(self, c):
        q, m = c.query, c.method
        if m == "PUT" and not any(k in q for k in ("acl", "tagging", "versioning", "cors", "policy", "lifecycle", "encryption")):
            return await self.create_bucket(c)
        if m == "PUT":
            self.need_write(c)
            await self.bucket_node(c.bucket)
            if "versioning" in q:
                raise S3Error(501, "NotImplemented", "Versioning is not supported. Use git history on the storage branch instead.")
            if "acl" in q or "tagging" in q:
                return Response(status_code=200)
            raise S3Error(501, "NotImplemented", "That bucket configuration is not supported.")
        if m == "DELETE":
            if any(k in q for k in ("tagging", "cors", "policy", "lifecycle", "encryption")):
                await self.bucket_node(c.bucket)
                return Response(status_code=204)
            return await self.delete_bucket(c)
        if m == "HEAD":
            await self.bucket_node(c.bucket)
            return Response(status_code=200, headers={"x-amz-bucket-region": config.get("s3_region")})
        if m == "POST" and "delete" in q:
            return await self.delete_objects(c)
        if m != "GET":
            raise S3Error(405, "MethodNotAllowed", "The specified method is not allowed against this resource.")
        await self.bucket_node(c.bucket)
        if "location" in q:
            r = config.get("s3_region")
            return Response(xml_doc("LocationConstraint", "" if r == "us-east-1" else escape(r)), media_type="application/xml")
        if "versioning" in q:
            return xresp("VersioningConfiguration")
        if "acl" in q:
            return self.acl_response()
        if "uploads" in q:
            return await self.list_uploads(c)
        for sub, code, msg in (("tagging", "NoSuchTagSet", "The TagSet does not exist"), ("cors", "NoSuchCORSConfiguration", "The CORS configuration does not exist"),
                               ("policy", "NoSuchBucketPolicy", "The bucket policy does not exist"), ("lifecycle", "NoSuchLifecycleConfiguration", "The lifecycle configuration does not exist"),
                               ("encryption", "ServerSideEncryptionConfigurationNotFoundError", "The server side encryption configuration was not found"),
                               ("object-lock", "ObjectLockConfigurationNotFoundError", "Object Lock configuration does not exist for this bucket")):
            if sub in q:
                raise S3Error(404, code, msg)
        if any(k in q for k in SUBRESOURCES_501):
            raise S3Error(501, "NotImplemented", "A header you provided implies functionality that is not implemented")
        return await self.list_objects(c, v2=q.get("list-type") == "2")

    async def create_bucket(self, c):
        self.need_write(c)
        if c.who.scoped:
            raise S3Error(403, "AccessDenied", "Keys restricted to specific buckets can't create buckets.")
        path = self.vbucket(c.bucket, create=True)
        idx = await self.idx()
        n = idx.files.get(path)
        if n and not n.is_dir:
            raise S3Error(409, "BucketAlreadyExists", "A file with that name already exists.", BucketName=c.bucket)
        if n:
            raise S3Error(409, "BucketAlreadyOwnedByYou", "Your previous request to create the named bucket succeeded and you already own it.", BucketName=c.bucket)

        async def apply(tx):
            tx.mkdir(path)
        await self.batch.submit(apply, label=f"S3: create bucket {c.bucket}")
        return Response(status_code=200, headers={"Location": "/" + c.bucket})

    async def delete_bucket(self, c):
        self.need_write(c)
        if c.who.scoped:
            raise S3Error(403, "AccessDenied", "Keys restricted to specific buckets can't delete buckets.")
        n, idx = await self.bucket_node(c.bucket)
        if any(True for _ in self._files_below(idx, n.path)):
            raise S3Error(409, "BucketNotEmpty", "The bucket you tried to delete is not empty", BucketName=c.bucket)

        async def apply(tx):
            tx.delete([n.path], permanent=True)
        await self.batch.submit(apply, label=f"S3: delete bucket {c.bucket}")
        self._lists.clear()
        return Response(status_code=204)

    @staticmethod
    def _files_below(idx, path):
        for n in idx.files.walk(path):
            if not n.is_dir:
                yield n

    # -- listing ------------------------------------------------------------------------------------
    async def entries(self, idx, bucket):
        ck = (idx.key, bucket)
        hit = self._lists.get(ck)
        if hit:
            return hit

        def build():
            base = "/" + bucket + "/"
            out = []
            for n in idx.files.walk("/" + bucket):
                k = n.path[len(base):]
                if n.is_dir:
                    if not idx.files.children.get(n.path):
                        out.append((k + "/", n))          # an empty folder is listed as a folder marker, like the console makes
                else:
                    out.append((k, n))
            out.sort(key=lambda t: t[0])
            return out, [t[0] for t in out]
        hit = await aio.run(build)
        for k in [k for k in self._lists if k[0] != idx.key]:
            del self._lists[k]
        if len(self._lists) >= 16:
            self._lists.pop(next(iter(self._lists)))
        self._lists[ck] = hit
        return hit

    @staticmethod
    def _resume(keys, marker, prefix, delim):
        if delim and marker.startswith(prefix):
            j = marker.find(delim, len(prefix))
            if j >= 0:
                return bisect_left(keys, after(marker[:j + len(delim)]))
        return bisect_right(keys, marker)

    async def list_objects(self, c, v2):
        q = c.query
        n, idx = await self.bucket_node(c.bucket)
        prefix, delim = q.get("prefix", ""), q.get("delimiter", "")
        try:
            maxkeys = int(q.get("max-keys", "1000"))
        except ValueError:
            raise S3Error(400, "InvalidArgument", "Provided max-keys not an integer or within integer range") from None
        if maxkeys < 0:
            raise S3Error(400, "InvalidArgument", "Argument maxKeys must be an integer between 0 and 2147483647")
        maxkeys = min(maxkeys, 1000)
        enc = q.get("encoding-type", "")
        if enc not in ("", "url"):
            raise S3Error(400, "InvalidArgument", "Invalid Encoding Method specified in Request")
        marker = ""
        if v2:
            tok = q.get("continuation-token", "")
            if tok:
                try:
                    marker = base64.urlsafe_b64decode(tok.encode() + b"=" * (-len(tok) % 4)).decode()
                except ValueError:
                    raise S3Error(400, "InvalidArgument", "The continuation token provided is incorrect") from None
            else:
                marker = q.get("start-after", "")
        else:
            marker = q.get("marker", "")
        entries, keys = await self.entries(idx, c.bucket)
        i = bisect_left(keys, prefix)
        if marker:
            i = max(i, self._resume(keys, marker, prefix, delim))
        contents, prefixes, last, truncated = [], [], None, False
        while i < len(keys) and maxkeys:
            k = keys[i]
            if not k.startswith(prefix):
                break
            if len(contents) + len(prefixes) >= maxkeys:
                truncated = True
                break
            if delim:
                j = k.find(delim, len(prefix))
                if j >= 0:
                    cp = k[:j + len(delim)]
                    prefixes.append(cp)
                    last = cp
                    i = bisect_left(keys, after(cp), i)
                    continue
            contents.append(entries[i])
            last = k
            i += 1
        e = (lambda s: quote(s)) if enc else (lambda s: s)
        body = _t("Name", c.bucket) + _t("Prefix", e(prefix))
        if delim:
            body += _t("Delimiter", e(delim))
        body += _t("MaxKeys", maxkeys)
        if enc:
            body += _t("EncodingType", "url")
        body += _t("IsTruncated", "true" if truncated else "false")
        if v2:
            body += _t("KeyCount", len(contents) + len(prefixes))
            if q.get("continuation-token"):
                body += _t("ContinuationToken", q["continuation-token"])
            if q.get("start-after"):
                body += _t("StartAfter", e(q["start-after"]))
            if truncated:
                body += _t("NextContinuationToken", base64.urlsafe_b64encode(last.encode()).decode().rstrip("="))
        else:
            body += _t("Marker", e(q.get("marker", "")))
            if truncated and last is not None:
                body += _t("NextMarker", e(last))
        owner = "<Owner><ID>ark</ID><DisplayName>ark</DisplayName></Owner>" if (not v2 or q.get("fetch-owner") == "true") else ""
        for k, node in contents:
            if node.is_dir:
                tag, size = EMPTY_MD5, 0
                ts = self.started
            else:
                tag, size, ts = self.etag_of(node), node.size, self.mtime_of(node)
            body += (f"<Contents>{_t('Key', e(k))}{_t('LastModified', iso(ts))}{_t('ETag', chr(34) + tag + chr(34))}"
                     f"{_t('Size', size)}{owner}{_t('StorageClass', 'STANDARD')}</Contents>")
        for p in prefixes:
            body += f"<CommonPrefixes>{_t('Prefix', e(p))}</CommonPrefixes>"
        return xresp("ListBucketResult", body)

    # -- objects ------------------------------------------------------------------------------------
    async def object_op(self, c):
        q, m = c.query, c.method
        h = c.headers
        if m in ("GET", "HEAD"):
            if "uploadId" in q:
                return await self.list_parts(c)
            if "acl" in q:
                await self.object_node(c)
                return self.acl_response()
            if "tagging" in q:
                await self.object_node(c)
                return xresp("Tagging", "<TagSet/>")
            return await self.get_object(c)
        if m == "PUT":
            self.need_write(c)
            if "partNumber" in q and "uploadId" in q:
                return await (self.upload_part_copy(c) if "x-amz-copy-source" in h else self.upload_part(c))
            if "acl" in q or "tagging" in q:
                await self.object_node(c)
                await Body(c.request, c.auth, h).read_all(MAX_XML)
                return Response(status_code=200)
            if "x-amz-copy-source" in h:
                return await self.copy_object(c)
            return await self.put_object(c)
        if m == "DELETE":
            self.need_write(c)
            if "uploadId" in q:
                return await self.abort_upload(c)
            if "tagging" in q:
                return Response(status_code=204)
            return await self.delete_object(c)
        if m == "POST":
            self.need_write(c)
            if "uploads" in q:
                return await self.create_upload(c)
            if "uploadId" in q:
                return await self.complete_upload(c)
            raise S3Error(501, "NotImplemented", "That operation is not supported.")
        raise S3Error(405, "MethodNotAllowed", "The specified method is not allowed against this resource.")

    @staticmethod
    def acl_response():
        return xresp("AccessControlPolicy", f"<Owner>{_t('ID', 'ark')}</Owner><AccessControlList><Grant><Grantee xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\" xsi:type=\"CanonicalUser\">{_t('ID', 'ark')}</Grantee>{_t('Permission', 'FULL_CONTROL')}</Grant></AccessControlList>")

    async def object_node(self, c, idx=None):
        _b, idx = await self.bucket_node(c.bucket, idx)
        vpath, marker = self.vkey(c.bucket, c.key)
        n = idx.files.get(vpath)
        if not n:
            raise no_key(c.key)
        if marker != n.is_dir:
            raise no_key(c.key)
        if n.is_dir and idx.files.children.get(n.path):
            raise no_key(c.key)
        return n, idx

    @staticmethod
    def _http_date(ts):
        return formatdate(ts, usegmt=True)

    async def get_object(self, c):
        n, idx = await self.object_node(c)
        head = c.method == "HEAD"
        size = 0 if n.is_dir else n.size
        tag = EMPTY_MD5 if n.is_dir else self.etag_of(n)
        ts = self.started if n.is_dir else self.mtime_of(n)
        h = {"ETag": f'"{tag}"', "Last-Modified": self._http_date(ts), "Accept-Ranges": "bytes",
             "Content-Type": "application/x-directory" if n.is_dir else self.mime_of(n.name)}
        q = c.query
        for qk, hk in (("response-content-type", "Content-Type"), ("response-content-disposition", "Content-Disposition"),
                       ("response-cache-control", "Cache-Control"), ("response-content-encoding", "Content-Encoding"),
                       ("response-content-language", "Content-Language"), ("response-expires", "Expires")):
            if q.get(qk):
                h[hk] = q[qk]
        hd = c.headers
        etag_q = f'"{tag}"'

        def etags(v):
            return {x.strip().removeprefix("W/") for x in v.split(",")}
        if "if-match" in hd and "*" not in etags(hd["if-match"]) and etag_q not in etags(hd["if-match"]):
            raise S3Error(412, "PreconditionFailed", "At least one of the pre-conditions you specified did not hold")
        with contextlib.suppress(TypeError, ValueError):
            if "if-unmodified-since" in hd and "if-match" not in hd and ts > parsedate_to_datetime(hd["if-unmodified-since"]).timestamp():
                raise S3Error(412, "PreconditionFailed", "At least one of the pre-conditions you specified did not hold")
        not_modified = False
        if "if-none-match" in hd:
            not_modified = "*" in etags(hd["if-none-match"]) or etag_q in etags(hd["if-none-match"])
        elif "if-modified-since" in hd:
            with contextlib.suppress(TypeError, ValueError):
                not_modified = ts <= parsedate_to_datetime(hd["if-modified-since"]).timestamp()
        if not_modified:
            return Response(status_code=304, headers={k: v for k, v in h.items() if k in ("ETag", "Last-Modified")})
        status, lo, hi = 200, 0, size
        rng = hd.get("range", "")
        if rng and size:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    a = int(m.group(1))
                    b = min(int(m.group(2)) if m.group(2) else size - 1, size - 1)
                else:
                    a, b = max(0, size - int(m.group(2))), size - 1
                if a > b or a >= size:
                    raise S3Error(416, "InvalidRange", "The requested range is not satisfiable", RequestedRange=rng, ActualObjectSize=size)
                status, lo, hi = 206, a, b + 1
                h["Content-Range"] = f"bytes {a}-{b}/{size}"
        h["Content-Length"] = str(hi - lo)
        if head or n.is_dir or hi == lo:
            return Response(status_code=status, headers=h)
        reader = self.store.reader(n, idx)
        gen = reader.iter(lo, hi)
        first = await anext(gen, b"")                    # authenticate / fetch the first block now so errors are clean

        async def chain():
            try:
                if first:
                    yield first
                async for chunk in gen:
                    yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await gen.aclose()
        ct = h.pop("Content-Type")
        return StreamingResponse(chain(), status_code=status, headers=h, media_type=ct)

    # -- writing ------------------------------------------------------------------------------------
    def size_limit(self):
        return config.get("max_upload_mb") * 1048576

    async def put_object(self, c):
        await self.bucket_node(c.bucket)
        vpath, marker = self.vkey(c.bucket, c.key)
        body = Body(c.request, c.auth, c.headers)
        limit = self.size_limit()
        if body.expected is not None and limit and body.expected > limit:
            raise S3Error(400, "EntityTooLarge", f"Your proposed upload exceeds the maximum allowed size ({config.get('max_upload_mb')} MB). Raise it in Settings.")
        if marker:
            if await body.read_all(1024):
                raise S3Error(400, "InvalidArgument", "A key ending in '/' is a folder marker and must have an empty body.")

            async def mk(tx):
                tx.mkdir(vpath)
            await self.batch.submit(mk, label=f"S3: create folder {c.key}")
            return Response(status_code=200, headers={"ETag": f'"{EMPTY_MD5}"'})
        self.conflict_check(await self.idx(), vpath)
        if body.expected is not None and body.expected <= SMALL:
            data = await body.read_all(SMALL)

            async def put(tx):
                await tx.put_bytes(vpath, data, policy="replace")
            await self.batch.submit(put, size=len(data), label=f"S3: put {vpath}")
        else:
            await self.put_stream(vpath, body)
        self.remember(vpath, body.etag, body.size)
        return Response(status_code=200, headers={"ETag": f'"{body.etag}"'})

    def remember(self, vpath, etag, size):
        n = self.store.idx.files.get(vpath) if self.store.idx else None
        if n and not n.is_dir and n.size == size:
            self.etags.put(n.sha, etag)

    async def stream_into(self, ing, body_blocks):
        st = ing.stager("s3")
        buf = bytearray()
        async for blk in body_blocks:
            buf += blk
            if len(buf) >= BLOCK:
                data = bytes(buf)
                buf.clear()
                await aio.run(st.write, data)
                await ing.maybe_flush()
        if buf:
            await aio.run(st.write, bytes(buf))
        return await aio.run(st.finish)

    async def with_ingest(self, run):
        bid = secrets.token_hex(8)
        ing = await Ingest.create(self.store, bid)
        self._register(bid, ing)
        ok = False
        try:
            res = await run(ing)
            ing.staged.clear()
            ok = True
            return res
        finally:
            with anyio.CancelScope(shield=True):
                if not ok:
                    await ing.abort()
                await ing.close()
                self._forget(bid)

    async def put_stream(self, vpath, body):
        async def run(ing):
            parts = await self.stream_into(ing, body.blocks())
            body.finish()                                # verify everything BEFORE the file becomes visible
            limit = self.size_limit()
            if limit and body.size > limit:
                raise S3Error(400, "EntityTooLarge", f"The object exceeds the upload limit ({config.get('max_upload_mb')} MB).")
            async with self.store.tx(ingest=ing) as tx:
                tx.put_staged(vpath, parts, ing.enc, policy="replace", expect=body.size)
                await self.store.commit(tx, f"S3: put {vpath}")
        await self.with_ingest(run)

    async def copy_object(self, c):
        self.need_write(c)
        src = unquote(c.headers["x-amz-copy-source"]).split("?", 1)[0].lstrip("/")
        sb, _, sk = src.partition("/")
        if not sk:
            raise S3Error(400, "InvalidArgument", "Copy Source must mention the source bucket and key: sourcebucket/sourcekey")
        if not c.who.can(sb):
            raise S3Error(403, "AccessDenied", "This access key is not allowed to read the source bucket.")
        sc = Ctx(**{s: getattr(c, s) for s in Ctx.__slots__})
        sc.bucket, sc.key = sb, sk
        n, idx = await self.object_node(sc)
        if n.is_dir:
            raise S3Error(400, "InvalidRequest", "Copying folder markers is not supported.")
        await self.bucket_node(c.bucket, idx)
        dpath, marker = self.vkey(c.bucket, c.key)
        if marker:
            raise S3Error(400, "InvalidArgument", "The destination key can't end with '/'.")
        self.conflict_check(idx, dpath)
        spath = n.path

        async def apply(tx):
            tx.move([spath], vfs.parent(dpath), policy="replace", newname=vfs.basename(dpath), copy=True)
        await self.batch.submit(apply, label=f"S3: copy {spath} to {dpath}")
        tag = self.etag_of(n)
        return xresp("CopyObjectResult", f"{_t('LastModified', iso(time.time()))}{_t('ETag', chr(34) + tag + chr(34))}")

    async def delete_object(self, c):
        _b, idx = await self.bucket_node(c.bucket)
        vpath, _marker = self.vkey(c.bucket, c.key)
        await self.delete_paths(idx, [vpath])
        return Response(status_code=204)

    async def delete_paths(self, idx, vpaths):
        """Delete objects (permanently: S3 has no trash) and the folders they leave empty, up to the bucket itself."""
        async def apply(tx):
            cur = self.store.idx or idx
            existing = [p for p in vpaths if cur.files.get(p)]
            removed = set(existing)
            for p in existing:
                d = vfs.parent(p)
                while d.count("/") >= 2:                 # deeper than "/<bucket>"
                    kids = [k for k in cur.files.children.get(d, ()) if k not in removed]
                    if kids:
                        break
                    removed.add(d)
                    d = vfs.parent(d)
            top = [p for p in removed if not any(a in removed for a in self._ancestors(p))]
            if top:
                tx.delete(sorted(top), permanent=True)
        try:
            await self.batch.submit(apply, label="S3: delete" if len(vpaths) != 1 else f"S3: delete {vpaths[0]}")
        except VfsError as e:
            if e.status != 404:
                raise

    @staticmethod
    def _ancestors(p):
        while p.count("/") > 1:
            p = vfs.parent(p)
            yield p

    async def delete_objects(self, c):
        self.need_write(c)
        _b, idx = await self.bucket_node(c.bucket)
        root = parse_xml(await Body(c.request, c.auth, c.headers).read_all(MAX_XML))
        quiet = (root.findtext("Quiet") or "").strip().lower() == "true"
        keys = [(o.findtext("Key") or "") for o in root.findall("Object")]
        if not keys or len(keys) > 1000:
            raise S3Error(400, "MalformedXML", "The XML you provided was not well-formed or did not validate against our published schema")
        ok, bad, paths = [], [], []
        for k in keys:
            try:
                paths.append(self.vkey(c.bucket, k)[0])
                ok.append(k)
            except S3Error as e:
                bad.append((k, e))
        if paths:
            await self.delete_paths(idx, paths)
        out = "" if quiet else "".join(f"<Deleted>{_t('Key', k)}</Deleted>" for k in ok)
        out += "".join(f"<Error>{_t('Key', k)}{_t('Code', e.code)}{_t('Message', e)}</Error>" for k, e in bad)
        return xresp("DeleteResult", out)

    # -- multipart uploads --------------------------------------------------------------------------
    @staticmethod
    def mpu_root():
        return config.DATA_DIR / "s3-mpu"

    def mpu_dir(self, uid):
        if not re.fullmatch(r"[0-9a-f]{32}", uid or ""):
            raise S3Error(404, "NoSuchUpload", "The specified upload does not exist. The upload ID may be invalid, or the upload may have been aborted or completed.", UploadId=uid)
        return self.mpu_root() / uid

    def mpu_meta(self, c):
        d = self.mpu_dir(c.query.get("uploadId"))
        try:
            meta = json.loads((d / "meta.json").read_text("utf-8"))
        except (OSError, ValueError):
            raise S3Error(404, "NoSuchUpload", "The specified upload does not exist.", UploadId=c.query.get("uploadId")) from None
        if meta["bucket"] != c.bucket or meta["key"] != c.key:
            raise S3Error(404, "NoSuchUpload", "The specified upload does not exist.", UploadId=c.query.get("uploadId"))
        return d, meta

    @staticmethod
    def save_meta(d, meta):
        tmp = d / "meta.json.tmp"
        tmp.write_text(json.dumps(meta), "utf-8")
        tmp.replace(d / "meta.json")

    async def create_upload(self, c):
        await self.bucket_node(c.bucket)
        vpath, marker = self.vkey(c.bucket, c.key)
        if marker:
            raise S3Error(400, "InvalidArgument", "Multipart uploads of folder markers are not supported.")
        uid = secrets.token_hex(16)
        d = self.mpu_root() / uid

        def mk():
            d.mkdir(parents=True)
            self.save_meta(d, {"bucket": c.bucket, "key": c.key, "created": time.time(), "parts": {}})
        await aio.run(mk)
        return xresp("InitiateMultipartUploadResult", f"{_t('Bucket', c.bucket)}{_t('Key', c.key)}{_t('UploadId', uid)}")

    async def write_part(self, c, d, meta, num, blocks):
        path = d / f"{num:05d}"
        tmp = d / f"{num:05d}.tmp{secrets.token_hex(3)}"
        md5, size = hashlib.md5(), 0
        try:
            async with await anyio.open_file(tmp, "wb") as f:
                async for blk in blocks:
                    md5.update(blk)
                    size += len(blk)
                    await f.write(blk)
            await aio.run(tmp.replace, path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        return md5.hexdigest(), size

    def part_number(self, c):
        try:
            num = int(c.query.get("partNumber", ""))
        except ValueError:
            num = 0
        if not 1 <= num <= MAX_PARTS:
            raise S3Error(400, "InvalidArgument", "Part number must be an integer between 1 and 10000, inclusive")
        return num

    async def upload_part(self, c):
        d, meta = self.mpu_meta(c)
        num = self.part_number(c)
        body = Body(c.request, c.auth, c.headers)
        etag, size = await self.write_part(c, d, meta, num, body.blocks())
        try:
            body.finish()
        except S3Error:
            with contextlib.suppress(OSError):
                (d / f"{num:05d}").unlink()
            raise
        await aio.run(self._record_part, d, num, etag, size)
        return Response(status_code=200, headers={"ETag": f'"{etag}"'})

    def _record_part(self, d, num, etag, size):
        meta = json.loads((d / "meta.json").read_text("utf-8"))
        meta["parts"][str(num)] = {"etag": etag, "size": size, "t": time.time()}
        self.save_meta(d, meta)

    async def upload_part_copy(self, c):
        d, meta = self.mpu_meta(c)
        num = self.part_number(c)
        src = unquote(c.headers["x-amz-copy-source"]).split("?", 1)[0].lstrip("/")
        sb, _, sk = src.partition("/")
        if not c.who.can(sb):
            raise S3Error(403, "AccessDenied", "This access key is not allowed to read the source bucket.")
        sc = Ctx(**{s: getattr(c, s) for s in Ctx.__slots__})
        sc.bucket, sc.key = sb, sk
        n, idx = await self.object_node(sc)
        lo, hi = 0, n.size
        rng = c.headers.get("x-amz-copy-source-range")
        if rng:
            m = re.fullmatch(r"bytes=(\d+)-(\d+)", rng.strip())
            if not m or int(m.group(1)) > int(m.group(2)) or int(m.group(1)) >= n.size:
                raise S3Error(400, "InvalidArgument", "The x-amz-copy-source-range value is not valid for this object")
            lo, hi = int(m.group(1)), min(int(m.group(2)) + 1, n.size)
        etag, size = await self.write_part(c, d, meta, num, self.store.reader(n, idx).iter(lo, hi))
        await aio.run(self._record_part, d, num, etag, size)
        return xresp("CopyPartResult", f"{_t('LastModified', iso(time.time()))}{_t('ETag', chr(34) + etag + chr(34))}")

    async def list_parts(self, c):
        d, meta = self.mpu_meta(c)
        try:
            maxp = min(int(c.query.get("max-parts", "1000")), 1000)
            after_n = int(c.query.get("part-number-marker", "0"))
        except ValueError:
            raise S3Error(400, "InvalidArgument", "Invalid part marker or max-parts") from None
        nums = sorted(int(k) for k in meta["parts"] if int(k) > after_n)
        page, more = nums[:maxp], len(nums) > maxp
        body = (_t("Bucket", c.bucket) + _t("Key", c.key) + _t("UploadId", c.query["uploadId"]) + _t("PartNumberMarker", after_n)
                + (_t("NextPartNumberMarker", page[-1]) if more and page else "") + _t("MaxParts", maxp) + _t("IsTruncated", "true" if more else "false"))
        for k in page:
            p = meta["parts"][str(k)]
            body += f"<Part>{_t('PartNumber', k)}{_t('LastModified', iso(p['t']))}{_t('ETag', chr(34) + p['etag'] + chr(34))}{_t('Size', p['size'])}</Part>"
        return xresp("ListPartsResult", body)

    async def list_uploads(self, c):
        def scan():
            out = []
            root = self.mpu_root()
            if root.exists():
                for d in root.iterdir():
                    with contextlib.suppress(OSError, ValueError, KeyError):
                        m = json.loads((d / "meta.json").read_text("utf-8"))
                        if m["bucket"] == c.bucket and m["key"].startswith(c.query.get("prefix", "")):
                            out.append((m["key"], d.name, m["created"]))
            return sorted(out)
        found = await aio.run(scan)
        body = _t("Bucket", c.bucket) + _t("MaxUploads", 1000) + _t("IsTruncated", "false")
        for k, uid, ts in found:
            body += f"<Upload>{_t('Key', k)}{_t('UploadId', uid)}{_t('StorageClass', 'STANDARD')}{_t('Initiated', iso(ts))}</Upload>"
        return xresp("ListMultipartUploadsResult", body)

    async def abort_upload(self, c):
        d, _meta = self.mpu_meta(c)
        await aio.run(shutil.rmtree, d, True)
        return Response(status_code=204)

    async def complete_upload(self, c):
        d, meta = self.mpu_meta(c)
        root = parse_xml(await Body(c.request, c.auth, c.headers).read_all(MAX_XML))
        wanted = []
        for p in root.findall("Part"):
            try:
                wanted.append((int(p.findtext("PartNumber")), (p.findtext("ETag") or "").strip().strip('"')))
            except (TypeError, ValueError):
                raise S3Error(400, "MalformedXML", "The XML you provided was not well-formed or did not validate against our published schema") from None
        if not wanted:
            raise S3Error(400, "MalformedXML", "You must specify at least one part")
        if [n for n, _ in wanted] != sorted({n for n, _ in wanted}):
            raise S3Error(400, "InvalidPartOrder", "The list of parts was not in ascending order. The parts list must be specified in order by part number.")
        total, digest = 0, b""
        for num, etag in wanted:
            p = meta["parts"].get(str(num))
            if not p or (etag and etag != p["etag"]):
                raise S3Error(400, "InvalidPart", "One or more of the specified parts could not be found. The part may not have been uploaded, or the specified entity tag may not match the part's entity tag.", UploadId=c.query["uploadId"])
            total += p["size"]
            digest += bytes.fromhex(p["etag"])
        limit = self.size_limit()
        if limit and total > limit:
            raise S3Error(400, "EntityTooLarge", f"Your proposed upload exceeds the maximum allowed size ({config.get('max_upload_mb')} MB).")
        vpath, _m = self.vkey(c.bucket, c.key)
        self.conflict_check(await self.idx(), vpath)
        final = f"{hashlib.md5(digest).hexdigest()}-{len(wanted)}"
        order = [n for n, _ in wanted]

        async def assemble():
            async def blocks():
                for num in order:
                    f = await aio.run(open, d / f"{num:05d}", "rb")
                    try:
                        while True:
                            blk = await aio.run(f.read, BLOCK)
                            if not blk:
                                break
                            yield blk
                    finally:
                        f.close()

            async def run(ing):
                parts = await self.stream_into(ing, blocks())
                async with self.store.tx(ingest=ing) as tx:
                    tx.put_staged(vpath, parts, ing.enc, policy="replace", expect=total)
                    await self.store.commit(tx, f"S3: put {vpath}")
            await self.with_ingest(run)
            self.remember(vpath, final, total)
            await aio.run(shutil.rmtree, d, True)

        # Assembling pushes to GitHub and can take longer than a client waits. Like S3 itself, answer 200 at once and
        # keep the connection alive with whitespace; the result (or an <Error>) follows in the body.
        task = asyncio.get_running_loop().create_task(assemble(), name="ark-s3-complete")
        task.add_done_callback(_quiet)
        rid, loc = c.rid, f"{c.request.url.scheme}://{c.request.headers.get('host', '')}/{c.bucket}/{quote(c.key)}"

        async def gen():
            yield b'<?xml version="1.0" encoding="UTF-8"?>\n'
            while True:
                done, _p = await asyncio.wait({task}, timeout=8)
                if done:
                    break
                yield b" "
            try:
                task.result()
                yield (f'<CompleteMultipartUploadResult xmlns="{NS}">{_t("Location", loc)}{_t("Bucket", c.bucket)}'
                       f'{_t("Key", c.key)}{_t("ETag", chr(34) + final + chr(34))}</CompleteMultipartUploadResult>').encode()
            except Exception as e:                                # noqa: BLE001
                err = e if isinstance(e, S3Error) else (from_vfs(e) if isinstance(e, VfsError) else S3Error(500, "InternalError", str(e)))
                yield (f'<Error>{_t("Code", err.code)}{_t("Message", err)}{_t("RequestId", rid)}</Error>').encode()
        return StreamingResponse(gen(), status_code=200, media_type="application/xml")

    # -- upkeep -------------------------------------------------------------------------------------
    def purge_uploads(self, max_age=7 * 86400):
        root = self.mpu_root()
        if not root.exists():
            return 0
        n, now = 0, time.time()
        for d in root.iterdir():
            try:
                if now - max(f.stat().st_mtime for f in [d, *d.iterdir()]) > max_age:
                    shutil.rmtree(d, ignore_errors=True)
                    n += 1
            except (OSError, ValueError):
                continue
        return n

    async def maintain(self):
        last = 0
        while True:
            await asyncio.sleep(10)
            try:
                await aio.run(self.etags.save)
                if time.time() - last > 3600:
                    last = time.time()
                    await aio.run(self.purge_uploads)
            except Exception:                                     # noqa: BLE001
                log.exception("S3 upkeep failed")


class S3Gateway:
    """ASGI middleware: signed S3 requests go to the S3 service, everything else to the website."""

    def __init__(self, app, service):
        self.app, self.service = app, service

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.service.wants(scope):
            return await self.service.serve(scope, receive, send)
        return await self.app(scope, receive, send)

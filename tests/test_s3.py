"""The S3-compatible API, exercised with the real boto3 SDK against a live server (local bare git repo as the remote)."""
import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import itertools
import os
import random
import threading
import time
import unittest
import urllib.request
import zlib

from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError

from arkstorage import config, s3, s3auth
from tests.api_harness import Api
from tests.helpers import ApiCase, sandbox
from tests.s3_harness import Live

_n = itertools.count(1)


def code(e):
    return e.exception.response["Error"]["Code"]


def status(e):
    return e.exception.response["ResponseMetadata"]["HTTPStatusCode"]


class S3Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = contextlib.ExitStack()
        cls.st, cls.remote = cls.stack.enter_context(sandbox(s3_enabled=True))
        cls.live = Live(cls.remote)
        cls.key = cls.live.key(label="test")
        cls.s3 = cls.live.client(cls.key)

    @classmethod
    def tearDownClass(cls):
        cls.live.close()
        cls.stack.close()

    def bucket(self):
        b = f"bkt-{next(_n)}-{random.randrange(10 ** 6)}"
        self.s3.create_bucket(Bucket=b)
        return b

    def keys(self, b, **kw):
        out, token = [], None
        while True:
            r = self.s3.list_objects_v2(Bucket=b, **({"ContinuationToken": token} if token else {}), **kw)
            out += [o["Key"] for o in r.get("Contents", [])]
            if not r["IsTruncated"]:
                return out
            token = r["NextContinuationToken"]


class Basics(S3Base):
    def test_bucket_lifecycle(self):
        b = self.bucket()
        self.assertIn(b, [x["Name"] for x in self.s3.list_buckets()["Buckets"]])
        self.s3.head_bucket(Bucket=b)
        with self.assertRaises(ClientError) as e:
            self.s3.create_bucket(Bucket=b)
        self.assertEqual(code(e), "BucketAlreadyOwnedByYou")
        self.assertEqual(self.s3.get_bucket_location(Bucket=b)["ResponseMetadata"]["HTTPStatusCode"], 200)
        self.s3.put_object(Bucket=b, Key="x", Body=b"1")
        with self.assertRaises(ClientError) as e:
            self.s3.delete_bucket(Bucket=b)
        self.assertEqual(code(e), "BucketNotEmpty")
        self.s3.delete_object(Bucket=b, Key="x")
        self.s3.delete_bucket(Bucket=b)
        with self.assertRaises(ClientError) as e:
            self.s3.head_bucket(Bucket=b)
        self.assertEqual(status(e), 404)
        with self.assertRaises(ClientError) as e:
            self.s3.create_bucket(Bucket="Bad_Name")
        self.assertEqual(code(e), "InvalidBucketName")

    def test_put_get_head_delete(self):
        b = self.bucket()
        for key, body in [("plain.txt", b"hello"), ("dir/sub/n\u00fc \u6587\u4ef6 +&=.txt", os.urandom(1000)), ("empty", b""),
                          ("a b/c+d", b"x" * 70000)]:
            r = self.s3.put_object(Bucket=b, Key=key, Body=body)
            self.assertEqual(r["ETag"], f'"{hashlib.md5(body).hexdigest()}"', key)
            g = self.s3.get_object(Bucket=b, Key=key)
            self.assertEqual(g["Body"].read(), body, key)
            self.assertEqual(g["ETag"], r["ETag"])
            h = self.s3.head_object(Bucket=b, Key=key)
            self.assertEqual(h["ContentLength"], len(body))
        self.assertEqual(self.s3.head_object(Bucket=b, Key="plain.txt")["ContentType"].split(";")[0], "text/plain")
        self.s3.put_object(Bucket=b, Key="plain.txt", Body=b"changed")                     # overwrite
        self.assertEqual(self.s3.get_object(Bucket=b, Key="plain.txt")["Body"].read(), b"changed")
        self.s3.delete_object(Bucket=b, Key="plain.txt")
        self.s3.delete_object(Bucket=b, Key="plain.txt")                                   # deleting twice is fine
        with self.assertRaises(ClientError) as e:
            self.s3.get_object(Bucket=b, Key="plain.txt")
        self.assertEqual(code(e), "NoSuchKey")
        with self.assertRaises(ClientError) as e:
            self.s3.head_object(Bucket=b, Key="plain.txt")
        self.assertEqual(status(e), 404)

    def test_ranges_and_conditionals(self):
        b = self.bucket()
        data = os.urandom(3_000_000)                                                      # three 1 MB pieces
        self.s3.put_object(Bucket=b, Key="r.bin", Body=data)
        for rng, want in [("bytes=0-4", data[:5]), ("bytes=-7", data[-7:]), ("bytes=1048570-1048600", data[1048570:1048601]),
                          ("bytes=2999990-", data[2999990:]), ("bytes=5-5", data[5:6])]:
            g = self.s3.get_object(Bucket=b, Key="r.bin", Range=rng)
            self.assertEqual(g["Body"].read(), want, rng)
            self.assertEqual(g["ResponseMetadata"]["HTTPStatusCode"], 206)
        with self.assertRaises(ClientError) as e:
            self.s3.get_object(Bucket=b, Key="r.bin", Range="bytes=9999999-")
        self.assertEqual(status(e), 416)
        etag = self.s3.head_object(Bucket=b, Key="r.bin")["ETag"]
        with self.assertRaises(ClientError) as e:
            self.s3.get_object(Bucket=b, Key="r.bin", IfNoneMatch=etag)
        self.assertEqual(status(e), 304)
        with self.assertRaises(ClientError) as e:
            self.s3.get_object(Bucket=b, Key="r.bin", IfMatch='"nope"')
        self.assertEqual(status(e), 412)
        self.assertEqual(self.s3.get_object(Bucket=b, Key="r.bin", IfMatch=etag)["ContentLength"], len(data))

    def test_streaming_put_and_checksums(self):
        b = self.bucket()
        big = os.urandom(9 * 1024 * 1024)                                                  # above the small-object path
        for calc in ("when_supported", "when_required"):
            c = self.live.client(self.key, request_checksum_calculation=calc)
            r = c.put_object(Bucket=b, Key=f"big-{calc}", Body=big)
            self.assertEqual(r["ETag"], f'"{hashlib.md5(big).hexdigest()}"')
            self.assertEqual(c.get_object(Bucket=b, Key=f"big-{calc}")["Body"].read(), big)
        # explicit checksums are verified
        c = self.live.client(self.key)
        c.put_object(Bucket=b, Key="ck", Body=b"abc", ChecksumAlgorithm="SHA256")
        c.put_object(Bucket=b, Key="ck1", Body=b"abc", ChecksumAlgorithm="SHA1")
        with self.assertRaises(ClientError) as e:
            c.put_object(Bucket=b, Key="bad", Body=b"abc", ContentMD5=base64.b64encode(hashlib.md5(b"zzz").digest()).decode())
        self.assertEqual(code(e), "BadDigest")
        with self.assertRaises(ClientError):
            self.s3.get_object(Bucket=b, Key="bad")

    def test_invalid_and_conflicting_keys(self):
        b = self.bucket()
        for k in ("a//b", "x.arkenc", "evil.arkparts/0000", "a/./b"):
            with self.assertRaises(ClientError, msg=k) as e:
                self.s3.put_object(Bucket=b, Key=k, Body=b"x")
            self.assertEqual(code(e), "InvalidArgument", k)
        self.s3.put_object(Bucket=b, Key="file", Body=b"x")
        with self.assertRaises(ClientError) as e:
            self.s3.put_object(Bucket=b, Key="file/child", Body=b"x")                    # a file can't also be a folder
        self.assertEqual(code(e), "KeyConflict")
        self.s3.put_object(Bucket=b, Key="d/x", Body=b"x")
        with self.assertRaises(ClientError) as e:
            self.s3.put_object(Bucket=b, Key="d", Body=b"x")
        self.assertEqual(code(e), "KeyConflict")
        self.assertEqual(self.s3.get_object(Bucket=b, Key="d/x")["Body"].read(), b"x")     # and nothing was damaged

    def test_copy_and_delete_many(self):
        b, b2 = self.bucket(), self.bucket()
        data = os.urandom(1500)
        self.s3.put_object(Bucket=b, Key="src/one.bin", Body=data)
        r = self.s3.copy_object(Bucket=b2, Key="deep/er/two.bin", CopySource={"Bucket": b, "Key": "src/one.bin"})
        self.assertEqual(r["CopyObjectResult"]["ETag"], f'"{hashlib.md5(data).hexdigest()}"')
        self.assertEqual(self.s3.get_object(Bucket=b2, Key="deep/er/two.bin")["Body"].read(), data)
        self.assertEqual(self.s3.head_object(Bucket=b2, Key="deep/er/two.bin")["ETag"], f'"{hashlib.md5(data).hexdigest()}"')
        self.s3.copy_object(Bucket=b, Key="src/one.bin", CopySource={"Bucket": b, "Key": "src/one.bin"})   # onto itself
        self.assertEqual(self.s3.get_object(Bucket=b, Key="src/one.bin")["Body"].read(), data)
        with self.assertRaises(ClientError) as e:
            self.s3.copy_object(Bucket=b2, Key="x", CopySource={"Bucket": b, "Key": "missing"})
        self.assertEqual(code(e), "NoSuchKey")
        for i in range(5):
            self.s3.put_object(Bucket=b2, Key=f"many/{i}", Body=b"x")
        r = self.s3.delete_objects(Bucket=b2, Delete={"Objects": [{"Key": f"many/{i}"} for i in range(5)] + [{"Key": "never/existed"}]})
        self.assertEqual(len(r["Deleted"]), 6)
        self.assertEqual(self.keys(b2), ["deep/er/two.bin"])
        r = self.s3.delete_objects(Bucket=b2, Delete={"Objects": [{"Key": "deep/er/two.bin"}], "Quiet": True})
        self.assertNotIn("Deleted", r)
        self.assertEqual(self.keys(b2), [])                                                 # no leftover folders
        self.s3.head_bucket(Bucket=b2)                                                      # the bucket itself stays

    def test_folder_markers(self):
        b = self.bucket()
        self.s3.put_object(Bucket=b, Key="photos/", Body=b"")
        self.assertEqual(self.keys(b), ["photos/"])
        self.assertEqual(self.s3.head_object(Bucket=b, Key="photos/")["ContentLength"], 0)
        self.s3.put_object(Bucket=b, Key="photos/a.jpg", Body=b"1")
        self.assertEqual(self.keys(b), ["photos/a.jpg"])                                    # no longer empty: no marker listed

    def test_parallel_small_writes_are_batched(self):
        b = self.bucket()
        errs = []

        def work(i):
            try:
                c = self.live.client(self.key)
                c.put_object(Bucket=b, Key=f"p/{i:02d}.txt", Body=f"file {i}".encode() * 50)
            except Exception as e:           # noqa: BLE001
                errs.append(e)
        ts = [threading.Thread(target=work, args=(i,)) for i in range(16)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs, [])
        self.assertEqual(self.keys(b), [f"p/{i:02d}.txt" for i in range(16)])


class Listing(S3Base):
    def test_ordering_prefix_delimiter_pagination(self):
        rnd = random.Random(7)
        segs = ["a", "b", "a.b", "a-b", "a b", "\u00e9", "1", "zz"]
        keys = set()
        while len(keys) < 45:
            keys.add("/".join(rnd.choice(segs) for _ in range(rnd.randint(1, 3))))
        keys = {k for k in keys if not any(o.startswith(k + "/") for o in keys)}              # an object can't be a folder too
        b = self.bucket()
        ts = []
        for k in keys:
            t = threading.Thread(target=lambda k=k: self.live.client(self.key).put_object(Bucket=b, Key=k, Body=k.encode()))
            ts.append(t)
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(self.keys(b), sorted(keys))                                         # S3's byte order, across all pages
        self.assertEqual(self.keys(b, MaxKeys=4), sorted(keys))
        cases = [("", "/"), ("a/", "/"), ("a", "/"), ("a.", ""), ("", "b"), ("a/b", "/"), ("zz/", "/"), ("\u00e9", "/")]
        for prefix, delim in cases:
            for size in (1, 3, 1000):
                got_k, got_p = [], []
                pages = self.s3.get_paginator("list_objects_v2").paginate(Bucket=b, Prefix=prefix, Delimiter=delim, PaginationConfig={"PageSize": size})
                for page in pages:
                    ks = [o["Key"] for o in page.get("Contents", [])]
                    ps = [p["Prefix"] for p in page.get("CommonPrefixes", [])]
                    self.assertLessEqual(len(ks) + len(ps), size)
                    got_k += ks
                    got_p += ps
                want_k, want_p = [], []
                for k in sorted(x for x in keys if x.startswith(prefix)):
                    j = k.find(delim, len(prefix)) if delim else -1
                    if j >= 0:
                        cp = k[:j + len(delim)]
                        if cp not in want_p:
                            want_p.append(cp)
                    else:
                        want_k.append(k)
                self.assertEqual((got_k, got_p), (want_k, want_p), (prefix, delim, size))
        # v1 listing with marker, and url-encoding of odd keys
        r = self.s3.list_objects(Bucket=b, MaxKeys=5)
        self.assertTrue(r["IsTruncated"])
        rest = self.s3.list_objects(Bucket=b, Marker=r["Contents"][-1]["Key"])
        self.assertEqual([o["Key"] for o in r["Contents"]] + [o["Key"] for o in rest["Contents"]], sorted(keys))
        r = self.s3.list_objects_v2(Bucket=b, StartAfter=sorted(keys)[3], MaxKeys=1)
        self.assertEqual(r["Contents"][0]["Key"], sorted(keys)[4])
        self.assertEqual(self.s3.list_objects_v2(Bucket=b, MaxKeys=0)["KeyCount"], 0)
        with self.assertRaises(ClientError) as e:
            self.s3.list_objects_v2(Bucket="nope-" + b)
        self.assertEqual(code(e), "NoSuchBucket")


class Multipart(S3Base):
    def test_multipart_roundtrip_and_composite_etag(self):
        b = self.bucket()
        data = os.urandom(11 * 1024 * 1024)
        cfg = TransferConfig(multipart_threshold=5 << 20, multipart_chunksize=5 << 20)
        self.s3.upload_fileobj(io.BytesIO(data), b, "m.bin", Config=cfg)
        h = self.s3.head_object(Bucket=b, Key="m.bin")
        self.assertEqual(h["ContentLength"], len(data))
        parts = [data[i:i + (5 << 20)] for i in range(0, len(data), 5 << 20)]
        want = hashlib.md5(b"".join(hashlib.md5(p).digest() for p in parts)).hexdigest() + f"-{len(parts)}"
        self.assertEqual(h["ETag"], f'"{want}"')
        self.assertEqual(self.s3.get_object(Bucket=b, Key="m.bin")["Body"].read(), data)
        mid = self.s3.get_object(Bucket=b, Key="m.bin", Range="bytes=1048000-6000000")["Body"].read()
        self.assertEqual(mid, data[1048000:6000001])
        self.assertEqual(self.s3.list_multipart_uploads(Bucket=b).get("Uploads", []), [])
        out = io.BytesIO()
        self.s3.download_fileobj(b, "m.bin", out, Config=TransferConfig(multipart_threshold=5 << 20, multipart_chunksize=5 << 20))
        self.assertEqual(out.getvalue(), data)
        # server-side multipart copy (UploadPartCopy): no bytes travel through the client
        self.s3.copy({"Bucket": b, "Key": "m.bin"}, b, "copy/m2.bin", Config=cfg)
        self.assertEqual(self.s3.get_object(Bucket=b, Key="copy/m2.bin")["Body"].read(), data)

    def test_manual_parts_errors_and_abort(self):
        b = self.bucket()
        up = self.s3.create_multipart_upload(Bucket=b, Key="x/y.bin")["UploadId"]
        p1 = self.s3.upload_part(Bucket=b, Key="x/y.bin", UploadId=up, PartNumber=2, Body=b"B" * 1000)
        p0 = self.s3.upload_part(Bucket=b, Key="x/y.bin", UploadId=up, PartNumber=1, Body=b"A" * 1000)
        listed = self.s3.list_parts(Bucket=b, Key="x/y.bin", UploadId=up)["Parts"]
        self.assertEqual([p["PartNumber"] for p in listed], [1, 2])
        self.assertEqual([u["UploadId"] for u in self.s3.list_multipart_uploads(Bucket=b)["Uploads"]], [up])
        with self.assertRaises(ClientError) as e:
            self.s3.complete_multipart_upload(Bucket=b, Key="x/y.bin", UploadId=up, MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": '"deadbeef"'}]})
        self.assertEqual(code(e), "InvalidPart")
        with self.assertRaises(ClientError) as e:
            self.s3.complete_multipart_upload(Bucket=b, Key="x/y.bin", UploadId=up, MultipartUpload={"Parts": [
                {"PartNumber": 2, "ETag": p1["ETag"]}, {"PartNumber": 1, "ETag": p0["ETag"]}]})
        self.assertEqual(code(e), "InvalidPartOrder")
        self.s3.complete_multipart_upload(Bucket=b, Key="x/y.bin", UploadId=up, MultipartUpload={"Parts": [
            {"PartNumber": 1, "ETag": p0["ETag"]}, {"PartNumber": 2, "ETag": p1["ETag"]}]})
        self.assertEqual(self.s3.get_object(Bucket=b, Key="x/y.bin")["Body"].read(), b"A" * 1000 + b"B" * 1000)
        with self.assertRaises(ClientError) as e:
            self.s3.list_parts(Bucket=b, Key="x/y.bin", UploadId=up)                       # finished uploads are gone
        self.assertEqual(code(e), "NoSuchUpload")
        up = self.s3.create_multipart_upload(Bucket=b, Key="gone.bin")["UploadId"]
        self.s3.upload_part(Bucket=b, Key="gone.bin", UploadId=up, PartNumber=1, Body=b"z")
        self.s3.abort_multipart_upload(Bucket=b, Key="gone.bin", UploadId=up)
        with self.assertRaises(ClientError) as e:
            self.s3.upload_part(Bucket=b, Key="gone.bin", UploadId=up, PartNumber=1, Body=b"z")
        self.assertEqual(code(e), "NoSuchUpload")
        with self.assertRaises(ClientError):
            self.s3.head_object(Bucket=b, Key="gone.bin")


class Security(S3Base):
    def test_bad_credentials(self):
        bad = dict(self.key, secret="x" * 40)
        with self.assertRaises(ClientError) as e:
            self.live.client(bad).list_buckets()
        self.assertEqual((status(e), code(e)), (403, "SignatureDoesNotMatch"))
        with self.assertRaises(ClientError) as e:
            self.live.client(dict(self.key, id="ARKNOSUCHKEY0000000A")).list_buckets()
        self.assertEqual(code(e), "InvalidAccessKeyId")

    def test_read_only_and_bucket_scoped_keys(self):
        b, other = self.bucket(), self.bucket()
        self.s3.put_object(Bucket=b, Key="k", Body=b"v")
        ro = self.live.client(self.live.key(label="ro", readonly=True))
        self.assertEqual(ro.get_object(Bucket=b, Key="k")["Body"].read(), b"v")
        for call in (lambda: ro.put_object(Bucket=b, Key="n", Body=b"x"), lambda: ro.delete_object(Bucket=b, Key="k"),
                     lambda: ro.create_bucket(Bucket="ro-new-bucket")):
            with self.assertRaises(ClientError) as e:
                call()
            self.assertEqual(code(e), "AccessDenied")
        scoped = self.live.client(self.live.key(label="one", buckets=[b]))
        self.assertEqual([x["Name"] for x in scoped.list_buckets()["Buckets"]], [b])
        scoped.put_object(Bucket=b, Key="mine", Body=b"1")
        with self.assertRaises(ClientError) as e:
            scoped.get_object(Bucket=other, Key="anything")
        self.assertEqual(code(e), "AccessDenied")
        with self.assertRaises(ClientError) as e:
            scoped.create_bucket(Bucket="scoped-new-bucket")
        self.assertEqual(code(e), "AccessDenied")

    def test_deleted_key_stops_working(self):
        k = self.live.key(label="temp")
        c = self.live.client(k)
        c.list_buckets()
        self.assertTrue(s3auth.delete_key(k["id"]))
        with self.assertRaises(ClientError) as e:
            c.list_buckets()
        self.assertEqual(code(e), "InvalidAccessKeyId")

    def test_presigned_urls(self):
        b = self.bucket()
        url = self.s3.generate_presigned_url("put_object", Params={"Bucket": b, "Key": "up/p q.txt"}, ExpiresIn=60)
        req = urllib.request.Request(url, data=b"via presigned", method="PUT")
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 200)
        url = self.s3.generate_presigned_url("get_object", Params={"Bucket": b, "Key": "up/p q.txt", "ResponseContentDisposition": "attachment; filename=x.txt"}, ExpiresIn=60)
        with urllib.request.urlopen(url) as r:
            self.assertEqual(r.read(), b"via presigned")
            self.assertEqual(r.headers["Content-Disposition"], "attachment; filename=x.txt")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url.replace("p%20q", "other"))
        self.assertEqual(e.exception.code, 403)
        short = self.s3.generate_presigned_url("get_object", Params={"Bucket": b, "Key": "up/p q.txt"}, ExpiresIn=1)
        time.sleep(2.2)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(short)
        self.assertEqual(e.exception.code, 403)

    def test_unsigned_requests_still_reach_the_website(self):
        with urllib.request.urlopen(self.live.url + "/healthz") as r:
            self.assertEqual(r.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as e:                                 # anonymous S3 access does not exist
            urllib.request.urlopen(self.live.url + "/some-bucket/key")
        self.assertNotEqual(e.exception.read()[:5], b"<?xml")

    def test_disabled_switch_and_cors(self):
        b = self.bucket()
        config.update({"s3_cors": "https://app.example.com"})
        try:
            req = urllib.request.Request(self.live.url + f"/{b}/k", method="OPTIONS", headers={
                "Origin": "https://app.example.com", "Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "x-amz-content-sha256,authorization"})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.headers["Access-Control-Allow-Origin"], "https://app.example.com")
            req = urllib.request.Request(self.live.url + f"/{b}/k", method="OPTIONS", headers={
                "Origin": "https://evil.example.com", "Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "authorization"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req)
            self.assertEqual(e.exception.code, 403)
            url = self.s3.generate_presigned_url("get_object", Params={"Bucket": b, "Key": "k"})
            with self.assertRaises(urllib.error.HTTPError) as e:                            # 404 but with CORS headers
                urllib.request.urlopen(urllib.request.Request(url, headers={"Origin": "https://app.example.com"}))
            self.assertEqual(e.exception.headers["Access-Control-Allow-Origin"], "https://app.example.com")
        finally:
            config.update({"s3_cors": ""})
        config.update({"s3_enabled": False})
        try:
            with self.assertRaises(ClientError) as e:
                self.s3.list_buckets()
            self.assertEqual((status(e), code(e)), (403, "AccessDenied"))
        finally:
            config.update({"s3_enabled": True})
        self.s3.list_buckets()


class Interop(ApiCase):
    """Objects are ordinary files: the web UI and S3 see the same data."""

    def test_ui_and_s3_share_the_same_files(self):
        with sandbox(s3_enabled=True) as (st, remote):
            live = Live(remote)
            try:
                s3c = live.client(live.key())
                s3c.create_bucket(Bucket="shared")
                s3c.put_object(Bucket="shared", Key="from/s3.txt", Body=b"made via S3")
                web = Api(st, remote)
                web.login()
                names = {e["name"] for e in web.call("get", "/api/list?path=/").get_json()["entries"]}
                self.assertIn("shared", names)
                self.assertEqual(web.call("get", "/api/raw?path=/shared/from/s3.txt").data, b"made via S3")
                web.upload([("from-ui.bin", os.urandom(2_500_000))], dest="/shared")
                listed = s3c.list_objects_v2(Bucket="shared")["Contents"]
                self.assertEqual(sorted(o["Key"] for o in listed), ["from-ui.bin", "from/s3.txt"])
                self.assertEqual(next(o for o in listed if o["Key"] == "from-ui.bin")["Size"], 2_500_000)
                # the S3 key admin API (session + CSRF protected)
                self.assertEqual(web.c.get("/api/s3").status_code, 200)
                made = web.call("post", "/api/s3/keys", json={"label": "ci", "readonly": True}).get_json()["key"]
                info = web.call("get", "/api/s3").get_json()
                self.assertIn(made["id"], [k["id"] for k in info["keys"]])
                self.assertNotIn("secret", str(info["keys"]))
                self.assertEqual(web.call("delete", "/api/s3/keys/" + made["id"]).status_code, 200)
                self.assertEqual(web.call("delete", "/api/s3/keys/" + made["id"]).status_code, 404)
            finally:
                live.close()

    def test_encrypted_storage_roundtrip(self):
        with sandbox(s3_enabled=True, encrypt=True, passphrase="correct horse") as (st, remote):
            live = Live(remote)
            try:
                c = live.client(live.key())
                c.create_bucket(Bucket="vault")
                data = os.urandom(2_200_000)
                c.put_object(Bucket="vault", Key="secret.bin", Body=data)
                self.assertEqual(c.get_object(Bucket="vault", Key="secret.bin")["Body"].read(), data)
                self.assertEqual(c.get_object(Bucket="vault", Key="secret.bin", Range="bytes=1048570-1048700")["Body"].read(), data[1048570:1048701])
                tree = asyncio.run(live.store.client.tree(config.get("branch")))[1]
                self.assertTrue(any(e["path"].startswith("files/vault/secret.bin.arkenc") for e in tree))
                self.assertFalse(any(e["path"] == "files/vault/secret.bin" for e in tree))
            finally:
                live.close()


class Protocol(unittest.TestCase):
    """The wire-level pieces that boto3 only exercises on some code paths."""

    def make_auth(self, mode):
        key = s3auth._signing_key("secret", "20260101", "us-east-1")
        return s3auth.Auth(s3auth.Principal({"id": "A"}), key, "0" * 64, "20260101T000000Z", "20260101/us-east-1/s3/aws4_request", mode, False)

    @staticmethod
    def encode(auth, data, signed, trailer, size=7):
        out, prev = b"", auth.seed

        def sig(chunk, prev):
            sts = f"AWS4-HMAC-SHA256-PAYLOAD\n{auth.amzdate}\n{auth.scope}\n{prev}\n{s3auth.EMPTY_SHA}\n{hashlib.sha256(chunk).hexdigest()}"
            return hmac.new(auth.key, sts.encode(), hashlib.sha256).hexdigest()
        for i in range(0, len(data), size):
            chunk = data[i:i + size]
            if signed:
                prev = sig(chunk, prev)
                out += f"{len(chunk):x};chunk-signature={prev}\r\n".encode() + chunk + b"\r\n"
            else:
                out += f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
        out += (f"0;chunk-signature={sig(b'', prev)}\r\n" if signed else "0\r\n").encode()
        crc = base64.b64encode(zlib.crc32(data).to_bytes(4, "big")).decode()
        if trailer:
            line = f"x-amz-checksum-crc32:{crc}\n"
            out += line.replace("\n", "\r\n").encode()
            if signed:
                last = sig(b"", prev)
                sts = f"AWS4-HMAC-SHA256-TRAILER\n{auth.amzdate}\n{auth.scope}\n{last}\n{hashlib.sha256(line.encode()).hexdigest()}"
                out += f"x-amz-trailer-signature:{hmac.new(auth.key, sts.encode(), hashlib.sha256).hexdigest()}\r\n".encode()
        return out + b"\r\n"

    async def decode(self, auth, wire, split):
        async def stream():
            for i in range(0, len(wire), split):
                yield wire[i:i + split]
        body = s3auth.ChunkedBody(auth)
        return b"".join([x async for x in body.iter(stream())]), body

    def test_aws_chunked_variants(self):
        data = os.urandom(1000)
        for mode, signed, trailer in [("STREAMING-AWS4-HMAC-SHA256-PAYLOAD", True, False), ("STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER", True, True),
                                      ("STREAMING-UNSIGNED-PAYLOAD-TRAILER", False, True)]:
            auth = self.make_auth(mode)
            for split in (1, 5, 64, 100000):
                wire = self.encode(auth, data, signed, trailer)
                got, body = asyncio.run(self.decode(auth, wire, split))
                self.assertEqual((got, body.size), (data, len(data)), (mode, split))
                if trailer:
                    self.assertIn("x-amz-checksum-crc32", body.trailers)

    def test_tampering_is_detected(self):
        data = os.urandom(100)
        auth = self.make_auth("STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER")
        wire = bytearray(self.encode(auth, data, True, True))
        wire[wire.index(b"\r\n") + 5] ^= 1                                                  # flip a data bit in the first chunk
        with self.assertRaises(s3auth.AuthError):
            asyncio.run(self.decode(auth, bytes(wire), 50))
        wire = self.encode(auth, data, True, True)
        with self.assertRaises(s3auth.AuthError):                                           # cut short
            asyncio.run(self.decode(auth, wire[:-30], 50))

    def test_virtual_hosted_addressing(self):
        with sandbox(s3_domain="s3.example.com") as (st, _remote):
            svc = s3.S3Service(st, lambda n: "x")
            self.assertEqual(svc.locate("/dir/file.txt", "photos.s3.example.com:8443"), ("photos", "dir/file.txt"))
            self.assertEqual(svc.locate("/", "photos.s3.example.com"), ("photos", ""))
            self.assertEqual(svc.locate("/photos/dir/file.txt", "s3.example.com"), ("photos", "dir/file.txt"))
            self.assertEqual(svc.locate("/photos", "localhost"), ("photos", ""))

    def test_keys_never_leak_secrets_and_are_private(self):
        with sandbox() as (_st, _r):
            k = s3auth.create_key("x")
            listing = s3auth.public_keys()
            self.assertNotIn(k["secret"], str(listing))
            mode = os.stat(config.DATA_DIR / "s3keys.json").st_mode & 0o777
            self.assertEqual(mode, 0o600)
            os.environ["ARK_S3_ACCESS_KEY"], os.environ["ARK_S3_SECRET_KEY"] = "ENVKEY", "envsecret"
            try:
                self.assertEqual(s3auth.lookup("ENVKEY")["secret"], "envsecret")
                self.assertTrue(any(x["env"] for x in s3auth.public_keys()))
            finally:
                del os.environ["ARK_S3_ACCESS_KEY"], os.environ["ARK_S3_SECRET_KEY"]


if __name__ == "__main__":
    unittest.main()

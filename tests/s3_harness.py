"""A real HTTP server (uvicorn on a thread) backed by the local bare git repository, so genuine S3 SDKs can talk to it."""
import threading
import time

import uvicorn

from arkstorage import s3auth
from arkstorage.app import create_app
from tests.helpers import FakeClient, FakeGit


class Live:
    def __init__(self, remote):
        self.app = create_app(testing=True)
        st = self.app.ark_store
        st.client, st.git = FakeClient(remote), FakeGit(remote)
        st.cache.client = st.client
        self.store = st
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning", lifespan="on", ws="none"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("server did not start")
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    def key(self, **kw):
        return s3auth.create_key(**kw)

    def client(self, key, **kw):
        import boto3
        from botocore.config import Config
        cfg = Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 1}, **kw)
        return boto3.client("s3", endpoint_url=self.url, aws_access_key_id=key["id"], aws_secret_access_key=key["secret"],
                            region_name="us-east-1", config=cfg)

    def close(self):
        self.server.should_exit = True
        self.thread.join(10)

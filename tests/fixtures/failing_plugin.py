"""A plugin that fails in the way its input names, to run in a real sandbox worker."""

import os
import time

from mcp_server.plugin_base import IPlugin


def _nest(depth: int) -> int:
    return _nest(depth + 1)


class Plugin(IPlugin):
    lang = "failing"

    def __init__(self, sqlite_store=None, enable_semantic=False):
        self.workspace_root = None

    def bind(self, ctx):
        if ctx.workspace_root == "fails":
            raise ValueError("cannot bind")
        self.workspace_root = ctx.workspace_root

    def supports(self, path):
        return True

    def indexFile(self, path, content):
        if content == "nested":
            _nest(0)
        if content == "value":
            raise ValueError("secret file text")
        if content == "memory":
            raise MemoryError()
        if content == "disk":
            raise OSError(28, "No space left on device")
        if content == "disk behind value":
            try:
                raise OSError(5, "Input/output error")
            except OSError as exc:
                raise ValueError("bad table") from exc
        if content == "import":
            raise ImportError("no such parser")
        if content == "exit":
            os._exit(9)
        if content == "slow":
            time.sleep(30)
        if content.startswith("burn "):
            end = time.process_time() + float(content.split()[1])
            while time.process_time() < end:
                pass
            return {"file": str(path), "symbols": [os.getpid()], "language": self.workspace_root}
        if content == "unserializable":
            return {"file": str(path), "symbols": [object()], "language": self.lang}
        return {"file": str(path), "symbols": [], "language": self.lang}

    def getDefinition(self, symbol):
        return None

    def findReferences(self, symbol):
        return []

    def search(self, query, opts=None):
        return []

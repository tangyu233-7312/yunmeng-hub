"""真实浏览器验收使用的最小 DevTools 客户端。只连接测试创建的临时浏览器。"""

import json
import time

EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)


class Cdp:
    def __init__(self, ws) -> None:
        self.ws = ws
        self._id = 0

    def send(self, method: str, **params):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=90))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 失败：{msg['error']}")
                return msg.get("result", {})

    def eval(self, expr: str):
        r = self.send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if r.get("exceptionDetails"):
            return {
                "__error__": str(
                    r["exceptionDetails"].get("exception", {}).get("description")
                )
            }
        return r.get("result", {}).get("value")

    def wait_for(self, expr: str, seconds: float = 20.0) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.eval(expr) is True:
                return True
            time.sleep(0.25)
        return False

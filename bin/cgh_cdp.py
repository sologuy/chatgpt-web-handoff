"""raw CDP 驱动 —— 纯 stdlib，零第三方依赖。

只做传输与通用页面操作，不含任何 ChatGPT 业务逻辑（那部分在 bin/cgh 里）。
连 127.0.0.1:9222 上用户日常那个 Chrome，与 chrome-devtools MCP 走同一个端口。
"""

import base64
import json
import os
import socket
import struct
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

HOST = "127.0.0.1"
PORT = 9222


class CdpError(Exception):
    pass


# ---------------------------------------------------------------- HTTP 探活


def http_json(path, method="GET", timeout=5):
    url = f"http://{HOST}:{PORT}{path}"
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        raise CdpError(f"连不上 {HOST}:{PORT} —— {e}")
    return json.loads(body) if body.strip() else None


def browser_version():
    return http_json("/json/version")


def list_pages():
    return [t for t in (http_json("/json/list") or []) if t.get("type") == "page"]


# ---------------------------------------------------------------- WebSocket


class _WS:
    """够用的 WebSocket 客户端：文本帧、分片重组、ping/pong。"""

    def __init__(self, url, timeout=60):
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=10)
        self.sock.settimeout(timeout)
        path = u.path + (f"?{u.query}" if u.query else "")
        key = base64.b64encode(os.urandom(16)).decode()
        hs = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {u.hostname}:{u.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(hs.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CdpError("WS 握手失败：连接被对端关闭")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0]
        if b" 101" not in status:
            raise CdpError(f"WS 握手失败：{status.decode('utf-8', 'replace')}")
        self._rx = rest

    def _exact(self, n, deadline=None):
        while len(self._rx) < n:
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("WS 读取超时")
                self.sock.settimeout(left)
            chunk = self.sock.recv(1 << 16)
            if not chunk:
                raise CdpError("WS 连接已关闭")
            self._rx += chunk
        out, self._rx = self._rx[:n], self._rx[n:]
        return out

    def _frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text):
        self._frame(0x1, text.encode("utf-8"))

    def recv(self, deadline=None):
        parts = []
        while True:
            b0, b1 = self._exact(2, deadline)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2, deadline))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8, deadline))[0]
            data = self._exact(n, deadline) if n else b""
            if opcode == 0x9:            # ping → 回 pong
                self._frame(0xA, data)
                continue
            if opcode == 0xA:            # pong
                continue
            if opcode == 0x8:
                raise CdpError("WS 被对端关闭")
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self._frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------- 会话


class Session:
    """一条 CDP 连接（浏览器级或页面级）。"""

    def __init__(self, ws_url, timeout=60):
        self.ws = _WS(ws_url, timeout)
        self._id = 0

    def call(self, method, params=None, timeout=60):
        self._id += 1
        mid = self._id
        deadline = time.monotonic() + timeout
        sock = getattr(self.ws, "sock", None)
        prev_timeout = sock.gettimeout() if sock is not None else None
        try:
            left = deadline - time.monotonic()
            if left <= 0:
                raise CdpError(f"{method} 超时（{timeout}s）")
            if sock is not None:
                sock.settimeout(left)
            try:
                self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            except (TimeoutError, socket.timeout):
                raise CdpError(f"{method} 超时（{timeout}s）")
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise CdpError(f"{method} 超时（{timeout}s）")
                if sock is not None:
                    sock.settimeout(left)
                try:
                    raw = self.ws.recv(deadline=deadline) if isinstance(self.ws, _WS) else self.ws.recv()
                except (TimeoutError, socket.timeout):
                    raise CdpError(f"{method} 超时（{timeout}s）")
                if time.monotonic() > deadline:
                    raise CdpError(f"{method} 超时（{timeout}s）")
                msg = json.loads(raw)
                if msg.get("id") != mid:
                    continue                  # 事件通知，本项目不订阅，直接丢
                if "error" in msg:
                    raise CdpError(f"{method} 失败：{msg['error'].get('message')}")
                return msg.get("result", {})
        finally:
            if sock is not None:
                try:
                    sock.settimeout(prev_timeout)
                except OSError:
                    pass

    def close(self):
        self.ws.close()


_DEAD = {"vis": None, "focus": False, "raf": False, "timer": False}


class Page(Session):
    """页面级会话：JS 求值 + 真实鼠标事件。"""

    def _check_guard(self, guard=None):
        fn = guard if guard is not None else getattr(self, "_host_guard", None)
        if fn:
            fn()

    def evaluate(self, expression, timeout=60):
        r = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            timeout,
        )
        if "exceptionDetails" in r:
            desc = r["exceptionDetails"].get("exception", {}).get("description")
            raise CdpError(f"JS 异常：{desc or json.dumps(r['exceptionDetails'], ensure_ascii=False)}")
        return r.get("result", {}).get("value")

    def call_fn(self, body, arg=None, timeout=60):
        """把 arg 以 JSON 字面量注入函数体求值，规避一切转义问题。"""
        literal = json.dumps(arg, ensure_ascii=False)
        return self.evaluate(f"(async (ARG) => {{{body}}})({literal})", timeout)

    def press(self, key, vk, times=1, gap=0.45):
        """按方向键之类的功能键。ChatGPT 的档位滑块只吃键盘，点不动。"""
        for _ in range(times):
            self._check_guard()
            for t in ("rawKeyDown", "keyUp"):
                self.call("Input.dispatchKeyEvent",
                          {"type": t, "key": key, "code": key,
                           "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})
            time.sleep(gap)

    def set_file_input(self, finder_js, paths, timeout=60, guard=None,
                       expected_hosts=None, expected_url_path=None):
        """把本地文件塞进一个 <input type=file>。

        走 DOM.setFileInputFiles 而不是模拟点击——点了会弹系统文件选择框，
        那是原生窗口，CDP 够不着，一弹就把整条自动化堵死。
        需要元素的 objectId，所以这里不能用 evaluate（它 returnByValue）。
        """
        want_p = (expected_url_path.rstrip("/") or "/") if expected_url_path is not None else None
        exp_hosts = sorted(expected_hosts) if expected_hosts else None

        def _verify_ctx():
            self._check_guard(guard)
            if guard is None and (exp_hosts is not None or want_p is not None):
                r_loc = self.call(
                    "Runtime.evaluate",
                    {"expression": "({host: location.host, path: location.pathname})", "returnByValue": True},
                    timeout,
                )
                loc = (r_loc.get("result") or {}).get("value")
                if not isinstance(loc, dict):
                    raise CdpError("设置文件输入框前无法读取页面位置")
                if exp_hosts is not None and loc.get("host") not in exp_hosts:
                    self._check_guard()
                    raise CdpError(f"设置文件输入框前页面离开白名单域名：{loc.get('host')}")
                if want_p is not None:
                    got_p = (loc.get("path") or "/").rstrip("/") or "/"
                    if got_p != want_p:
                        raise CdpError(f"设置文件输入框前页面路径变为 {got_p}，与预期 {want_p} 不一致")

        _verify_ctx()
        expr_parts = []
        if exp_hosts:
            expr_parts.append(
                f"const _h = {json.dumps(exp_hosts)}; "
                "if (!_h.includes(location.host)) throw new Error('CGH_WRONG_HOST:' + location.host);"
            )
        if want_p is not None:
            expr_parts.append(
                "const _np = p => ((p || '/').replace(/\\/+$/, '') || '/'); "
                f"const _wp = {json.dumps(want_p)}; "
                "if (_np(location.pathname) !== _wp) throw new Error('CGH_PATH_CHANGED:' + location.pathname);"
            )
        if expr_parts:
            expr = f"(() => {{{' '.join(expr_parts)} return ({finder_js});}})()"
        else:
            expr = "(" + finder_js + ")"
        r = self.call("Runtime.evaluate",
                      {"expression": expr, "returnByValue": False}, timeout)
        if "exceptionDetails" in r:
            desc = r["exceptionDetails"].get("exception", {}).get("description") or r["exceptionDetails"].get("text")
            if desc and ("CGH_WRONG_HOST:" in desc or "CGH_PATH_CHANGED:" in desc):
                self._check_guard(guard)
                raise CdpError(f"设置文件输入框前页面状态变化：{desc}")
            raise CdpError(f"定位失败：文件输入框求值异常 {r['exceptionDetails'].get('text')}")
        obj = r.get("result", {})
        if obj.get("subtype") == "null" or "objectId" not in obj:
            _verify_ctx()
            raise CdpError("定位失败：页面上没有可用的文件输入框")
        try:
            _verify_ctx()
            self.call("DOM.setFileInputFiles",
                      {"files": [str(x) for x in paths], "objectId": obj["objectId"]}, timeout)
            _verify_ctx()
        finally:
            try: self.call("Runtime.releaseObject", {"objectId": obj["objectId"]}, 10)
            except Exception: pass

    def unfreeze(self, check=True):
        """让后台标签页照常渲染，并自检确实生效了。

        Chrome 会冻结/节流不可见的标签页：ChatGPT 的流式回答虽然收到了，
        DOM 却不更新（实测卡在 5 个字，解冻后瞬间跳到 4243）。轮询读到的
        就是冻住的旧内容，接着会被判成「生成停了」。
        这两个开关让页面以为自己可见且有焦点，从而免掉「把标签页调到前台」。

        两个开关作用边界不同，都要留：前者解除页面生命周期 frozen，
        后者模拟 focused/active。**做完必须自检**——这两个是 experimental CDP API，
        Chrome 换个版本语义就可能变；不自检的话失效了也不报错，
        表现成「回答永远只有 5 个字」「菜单永远点不开」这类查不出来的怪事。

        check=False 用于新建 target：两个开关要赶在导航开始前施加，
        但那会儿还没有执行上下文，自检得推迟到页面加载完再补做。
        """
        for method, params in (("Page.setWebLifecycleState", {"state": "active"}),
                               ("Emulation.setFocusEmulationEnabled", {"enabled": True})):
            try:
                self.call(method, params)
            except CdpError:
                pass          # 老版本 Chrome 可能没有，留给下面的自检去判
        if not check:
            return None
        return self._verify_awake()

    def _verify_awake(self, budget=30):
        """反复探到通过为止，探不通才判失败。

        单次探测不能当判决：页面跑长主线程任务时（ChatGPT 刚加载完那阵最典型），
        连 setTimeout 都被挡住，探针会超时——那是"页面忙"，不是"页面冻住了"。
        一次失败就终止作业等于把假阴性做成了故障。

        budget 是**整次自检的绝对总预算**，每次探测都按剩余时间收窄。
        不这么做的话，快探超时 + evaluate 超时 + socket 超时会逐层累加，
        实测最坏要 42s 才判定——多层 timeout 相乘是没有上界的。
        """
        deadline = time.time() + budget
        awake = None
        is_awake = lambda a: bool(
            a and a.get("vis") == "visible" and a.get("focus")
            and a.get("raf") and a.get("timer")
        )
        while True:
            awake = self._awake_probe(1500, deadline)
            if time.time() > deadline:
                awake = _DEAD
                break
            if is_awake(awake):
                break
            if time.time() >= deadline:
                break
            # 重新施加一次再宽限地探——override 可能是真丢了，也可能只是页面忙
            for method, params in (("Page.setWebLifecycleState", {"state": "active"}),
                                   ("Emulation.setFocusEmulationEnabled", {"enabled": True})):
                left = deadline - time.time()
                if left <= 0:
                    break
                try:
                    self.call(method, params, timeout=min(10.0, left))
                except CdpError:
                    pass
            if time.time() >= deadline:
                break
            awake = self._awake_probe(5000, deadline)
            if time.time() > deadline:
                awake = _DEAD
                break
            if is_awake(awake):
                break
            left = deadline - time.time()
            if left <= 0:
                break
            time.sleep(min(1.0, left))

        if not is_awake(awake):
            raise CdpError(
                f"后台标签页解冻失败（visibilityState={awake and awake.get('vis')}, "
                f"hasFocus={awake and awake.get('focus')}, rAF={awake and awake.get('raf')}, "
                f"timer={awake and awake.get('timer')}）"
                "——页面会停止渲染，读到的进度都是冻住的旧值")
        return awake

    _PROBE = """(async (MS) => {
      const frames = new Promise(r => {
        let n = 0;
        const t = setTimeout(() => r(false), MS);
        const step = () => (++n >= 2) ? (clearTimeout(t), r(true)) : requestAnimationFrame(step);
        requestAnimationFrame(step);
      });
      const timer = new Promise(r => {
        const t = setTimeout(() => r(false), MS);
        setTimeout(() => (clearTimeout(t), r(true)), 0);
      });
      return {vis: document.visibilityState, focus: document.hasFocus(),
              raf: await frames, timer: await timer};
    })"""

    def _awake_probe(self, ms, deadline=None):
        """rAF 连测两帧 + 一个宏任务心跳。两者都通才算 scheduler 真的在跑。

        单帧 rAF 分不清「刚好赶上一帧」和「持续在跑」；只看 rAF 也分不清
        「渲染被节流」和「整个页面被冻住」——后者连 setTimeout 都不走。
        页面被彻底冻住时 JS 根本不执行，这里会超时，同样按解冻失败论。
        """
        wait = ms / 1000.0 + 8
        if deadline is not None:
            left = deadline - time.time()
            if left <= 0:
                return _DEAD
            wait = min(wait, left)
            ms = min(ms, max(200, (wait - 0.5) * 1000))   # 留 0.5s 给往返
        try:
            return self.evaluate(f"{self._PROBE}({int(ms)})", timeout=wait)
        except (CdpError, OSError):
            # OSError 包含 socket 超时：页面彻底冻住时 evaluate 永不返回，
            # 底层 recv 先超时抛裸异常，只捕 CdpError 会漏掉这条最要命的路径。
            # 探针跑不动可能是真冻住，也可能只是主线程正忙。
            # 这里不下结论，返回全 false 让 _verify_awake 的预算去判。
            return _DEAD

    def url(self):
        return self.evaluate("location.href")

    def host(self):
        return self.evaluate("location.host")

    # -- 鼠标 ------------------------------------------------------------

    def click_point(self, x, y, guard=None, post_press_guard=None):
        """派发真实鼠标事件（Radix 等库依赖 trusted event，JS .click() 不可靠）。"""
        self._check_guard(guard)
        base = {"x": x, "y": y, "button": "left", "clickCount": 1}
        self.call("Input.dispatchMouseEvent", dict(base, type="mouseMoved", button="none", clickCount=0))
        self._check_guard(guard)
        self.call("Input.dispatchMouseEvent", dict(base, type="mousePressed"))
        if post_press_guard:
            post_press_guard()
        else:
            self._check_guard(guard)
        self.call("Input.dispatchMouseEvent", dict(base, type="mouseReleased"))

    def hit_point(self, finder_js):
        """返回该元素真正可点的坐标；不可点返回 None。

        「在 DOM 里」不等于「能点」：ChatGPT 的菜单把折叠内容留在 DOM 里、用
        overflow:clip 裁掉，此时元素照样有非零 rect，但那个坐标上最上层是菜单
        底下的页面。照着点既点不到目标，还会把菜单点关。所以必须做命中测试。
        """
        # 只在目标中心越界或被遮挡时才 scrollIntoView。无条件滚会把下拉菜单
        # （overflow:auto 的小容器）滚得每次探测都换位置，坐标永远稳定不下来。
        return self.evaluate(
            "(() => { const el = (" + finder_js + "); if (!el) return null;"
            " let r = el.getBoundingClientRect();"
            " if (r.top + r.height/2 < 0 || r.top + r.height/2 >= innerHeight"
            " || r.left + r.width/2 < 0 || r.left + r.width/2 >= innerWidth"
            " || !el.contains(document.elementFromPoint(r.left + r.width/2, r.top + r.height/2))) {"
            "   el.scrollIntoView({block:'center'}); r = el.getBoundingClientRect(); }"
            " if (!r.width || !r.height) return null;"
            " const x = r.left + r.width/2, y = r.top + r.height/2;"
            " if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return null;"
            " const top = document.elementFromPoint(x, y);"
            " if (!top || !(top === el || el.contains(top))) return null;"
            " return {x, y}; })()"
        )

    def hittable(self, finder_js):
        return self.hit_point(finder_js) is not None

    def wait_hittable(self, finder_js, what="元素", timeout=15, stable=True, guard=None):
        """等到元素可命中；stable=True 还要求坐标连续两次读数一致。

        命中测试和实际点击之间隔着两三个 CDP 往返。菜单展开动画期间元素一直在动，
        「测的时候能命中」不等于「点下去还在原地」——不等稳定就会点空。
        """
        deadline = time.time() + timeout
        prev = None
        while time.time() < deadline:
            self._check_guard(guard)
            box = self.hit_point(finder_js)
            if box:
                if not stable:
                    return box
                if prev and abs(box["x"] - prev["x"]) < 2 and abs(box["y"] - prev["y"]) < 2:
                    return box
                prev = box
            else:
                prev = None
            time.sleep(0.25)
        raise CdpError(f"定位失败：{what}")

    # 后台标签页（visibilityState=hidden）没有合成帧，Input.dispatchMouseEvent 的坐标
    # 命中在浏览器进程侧会失败——事件哪儿都不到，元素连 pointerdown 都收不到。
    # 这种页只能在渲染进程里直接往元素上派发事件序列。Radix 之类的库看的是
    # pointerdown/click 有没有到，不检查 isTrusted，所以合成事件够用。
    _JS_CLICK = """((el, hostChk) => {
      const ok = () => !hostChk || hostChk();
      const r = el.getBoundingClientRect();
      const x = r.left + r.width / 2, y = r.top + r.height / 2;
      const base = {bubbles: true, cancelable: true, composed: true,
                    clientX: x, clientY: y, button: 0,
                    pointerId: 1, pointerType: 'mouse', isPrimary: true};
      const P = (t, o) => ok() && (el.dispatchEvent(new PointerEvent(t, {...base, ...o})), true);
      const M = (t, o) => ok() && (el.dispatchEvent(new MouseEvent(t, {...base, ...o})), true);
      for (const step of [
        () => P('pointerover', {buttons: 0}), () => P('pointerenter', {buttons: 0}),
        () => P('pointermove', {buttons: 0}), () => M('mousemove', {buttons: 0}),
        () => P('pointerdown', {buttons: 1}), () => M('mousedown', {buttons: 1}),
        () => P('pointerup', {buttons: 0}),   () => M('mouseup', {buttons: 0}),
        () => M('click', {buttons: 0}),
      ]) {
        if (!step()) return '__wrong_host__';
      }
      return ok() ? true : '__wrong_host__';
    })"""

    def click_js(self, finder_js, what="元素", timeout=15, guard=None):
        """点元素的可视中心。自带等待重试——ChatGPT 的 composer 与菜单都是分批渲染的，
        打一次就放弃会把「还没渲染完」误报成「UI 改版了」。

        页面可见时用真实鼠标事件（最贴近用户行为）；页面在后台时改用页内事件派发，
        否则点击会静默丢失。不为此把标签页调到前台——那会打断用户。
        """
        box = self.wait_hittable(finder_js, what, timeout, guard=guard)
        self._check_guard(guard)
        if self.evaluate("document.visibilityState") == "hidden":
            self._check_guard(guard)
            allowed = getattr(self, "_allowed_hosts", None)
            host_fn = (f"() => {json.dumps(list(allowed))}.includes(location.host)"
                       if allowed else "null")
            host_chk = f"if (!({host_fn})()) return '__wrong_host__'; " if allowed else ""
            res = self.evaluate(
                f"(() => {{ {host_chk}const el = ({finder_js}); "
                f"return el ? {self._JS_CLICK}(el, {host_fn}) : false; }})()"
            )
            if res == "__wrong_host__":
                self._check_guard(guard)
        else:
            self.click_point(box["x"], box["y"], guard=guard)
        return box


# ---------------------------------------------------------------- 页面管理


def _page_ws(target_id):
    for _ in range(20):
        for p in list_pages():
            if p.get("id") == target_id and p.get("webSocketDebuggerUrl"):
                return p["webSocketDebuggerUrl"]
        time.sleep(0.2)
    raise CdpError(f"新标签页 {target_id} 未出现在 /json/list")


def open_page(url, timeout=60, background=True, on_created=None, on_timeout=None):
    """新开标签页并返回 (Page, target_id)。走浏览器级 Target.createTarget，比 PUT /json/new 稳。

    默认后台创建：不抢焦点、不闪标签页。
    ⚠️ 实测（macOS / Chrome 151）`background` 这个参数**只在 Android 生效**，
    桌面端被忽略：新标签页照样成为它所在窗口的活动标签。
    它不会把 Chrome 这个 App 抢到最前（前台应用不变），但如果用户正看着
    那个窗口，会看到标签页被切走。要彻底避免就把那个窗口最小化——
    见 set_window_state()，最小化后页面照常渲染。
    """
    ver = browser_version()
    ws_url = ver.get("webSocketDebuggerUrl")
    if not ws_url:
        raise CdpError("/json/version 没有 webSocketDebuggerUrl，Chrome 未开远程调试？")
    browser = Session(ws_url)
    try:
        params = {"url": url, "background": background}
        try:
            target_id = browser.call("Target.createTarget", params)["targetId"]
        except CdpError:
            params.pop("background")          # 老版本 Chrome 不认 background
            target_id = browser.call("Target.createTarget", params)["targetId"]
    finally:
        browser.close()
    if on_created:
        on_created(target_id)     # 先交还归属，再连接和等待；失败也能找到这一页
    page = Page(_page_ws(target_id))
    page.call("Page.enable")
    page.call("Runtime.enable")
    page.unfreeze(check=False)         # 赶在导航前施加；自检等加载完再做
    # 新 target 刚建出来时还停在 about:blank，readyState 就已经是 complete。
    # 只等 readyState 会拿到空 host，让调用方的白名单校验误判成「页面不对」。
    transient_nav_errs = (
        "Cannot find default execution context",
        "Execution context was destroyed",
    )
    deadline = time.time() + timeout
    last_err = None
    while time.time() < deadline:
        try:
            state = page.evaluate("[document.readyState, location.host]")
        except CdpError as e:
            msg = str(e)
            if any(k in msg for k in transient_nav_errs):
                last_err = msg
                time.sleep(0.3)
                continue
            raise
        if state and state[1] and state[0] in ("interactive", "complete"):
            # 导航会重置 override，这里重新施加一次。
            # 但**不自检**：页面刚加载完正在跑 bundle，长主线程任务会把探针挡住，
            # 探出来的 false 是"忙"不是"冻"。自检留给 attach() 和 composer 就绪之后。
            page.unfreeze(check=False)
            return page, target_id
        time.sleep(0.3)
    diag_warn = None
    if on_timeout is not None:
        try:
            diag_warn = on_timeout(page)
        except Exception as se:
            diag_warn = str(se)
    try:
        cur = page.evaluate("location.href")
    except (CdpError, OSError) as e:
        err = str(e)
        if last_err and err != last_err and not any(k in err for k in transient_nav_errs):
            cur = f"{err}（此前导航瞬态错误：{last_err}）"
        else:
            cur = last_err or err
    finally:
        try:
            page.close()
        except Exception:
            pass
    warn_suffix = f"（{diag_warn}）" if diag_warn else ""
    raise CdpError(f"页面 {url} 在 {timeout}s 内未完成导航（当前 {cur}）{warn_suffix}")


def attach(target_id):
    page = Page(_page_ws(target_id))
    page.unfreeze()
    return page


def target_exists(target_id):
    return any(p.get("id") == target_id for p in list_pages())


def close_target(target_id):
    ws_url = browser_version().get("webSocketDebuggerUrl")
    if not ws_url:
        return
    browser = Session(ws_url)
    try:
        browser.call("Target.closeTarget", {"targetId": target_id})
    except CdpError:
        pass
    finally:
        browser.close()

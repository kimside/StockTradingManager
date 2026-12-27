"""키움 REST API 연결: 토큰, 호출한도, 조회/주문, 실시간 WebSocket"""
import asyncio
import datetime
import json
import os
import re
import time
import traceback
from urllib.parse import urlsplit

import aiohttp

MOCK_HOST = "mockapi.kiwoom.com"
REAL_HOST = "api.kiwoom.com"

API_PATH = {
    "ka00001": "/api/dostk/acnt",     # 계좌번호조회
    "kt00004": "/api/dostk/acnt",     # 계좌평가현황
    "kt00011": "/api/dostk/acnt",     # 증거금율별주문가능수량(미수불가주문가능금액)
    "ka10074": "/api/dostk/acnt",     # 일자별실현손익
    "ka10075": "/api/dostk/acnt",     # 미체결
    "ka10095": "/api/dostk/stkinfo",  # 지정종목 정보
    "ka10099": "/api/dostk/stkinfo",  # 시장별 종목 목록
    "ka10081": "/api/dostk/chart",    # 일봉
    "kt10000": "/api/dostk/ordr",     # 매수주문
    "kt10001": "/api/dostk/ordr",     # 매도주문
    "kt10003": "/api/dostk/ordr",     # 취소주문
}


RATE_LIMIT = 1700     # 호출한도 초과
INVALID_TOKEN = 8005  # 유효하지 않은 토큰
CHANGED_IP = 8010     # 토큰을 발급받은 뒤에 이 PC의 공인 IP가 바뀜
WRONG_SERVER = 8030   # 모의투자 서버에 실전투자 키를 보냈거나 그 반대
LOGIN_TIMEOUT = 10    # 실시간 서버 로그인 응답 대기시간(초)


class KiwoomError(Exception):
    """서버가 요청을 처리하지 않은 것이 확실한 오류"""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class UncertainError(Exception):
    """서버가 요청을 처리했는지 알 수 없는 오류(응답시간 초과, 연결 끊김 등)"""


KEY_FILE = re.compile(r"(app[ _-]?)?secret([ _-]?key)?|app[ _-]?key", re.IGNORECASE)


# 폴더의 키 파일을 계좌별로 묶는다(계좌번호_appkey.txt, 계좌번호_appsecret.txt)
# 반환값: ({계좌ID: (appkey, appsecret)}, 사용할 수 없는 파일에 대한 안내)
def loadKeys(keyDir):
    pairs, notices = {}, []
    for name in sorted(os.listdir(keyDir)):
        stem, extension = os.path.splitext(name)
        if extension.lower() != ".txt":
            continue
        match = KEY_FILE.search(stem)
        if match is None:
            notices.append("{0}: 파일 이름에 appkey 또는 appsecret이 없어 사용하지 않습니다.".format(name))
            continue

        with open(os.path.join(keyDir, name), "rb") as fileData:
            text = fileData.read().decode("utf-8-sig", "replace").strip()
        # 윈도우 폴더는 대소문자를 구분하지 않으므로 계좌ID도 구분하지 않는다
        accountId = (stem[:match.start()] + stem[match.end():]).strip(" ._-").lower() or "default"
        kind = "appsecret" if "secret" in match.group().lower() else "appkey"
        pairs.setdefault(accountId, {}).setdefault(kind, []).append((name, text))

    keys = {}
    for accountId, files in pairs.items():
        for kind in ("appkey", "appsecret"):
            names = [name for name, _ in files.get(kind, [])]
            if len(names) != 1:
                notices.append("{0}: {1} 파일이 {2}.".format(accountId, kind, "여러 개입니다(" + ", ".join(names) + ")" if names else "없습니다"))
                break
            if not re.fullmatch(r"[\x21-\x7e]+", files[kind][0][1]):
                notices.append("{0}: 키 내용이 비어 있거나 올바르지 않습니다.".format(names[0]))
                break
        else:
            key = (files["appkey"][0][1], files["appsecret"][0][1])
            same = [other for other, value in keys.items() if value[0] == key[0]]
            if same:
                notices.append("{0}: {1}과(와) 같은 App Key여서 사용하지 않습니다.".format(accountId, same[0]))
            else:
                keys[accountId] = key
    return keys, notices


class RateLimiter:
    """TR별 호출간격을 지킨다(모의투자: TR 1개당 초당 1회)"""

    def __init__(self, interval):
        self.interval = interval
        self.locks = {}
        self.nextTime = {}

    async def wait(self, apiId):
        async with self.locks.setdefault(apiId, asyncio.Lock()):
            loop = asyncio.get_running_loop()
            delay = self.nextTime.get(apiId, 0) - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            self.nextTime[apiId] = loop.time() + self.interval


class KiwoomClient:
    IDLE_SEC = 30   # 이 시간 동안 아무것도 받지 못하면 연결이 살아 있는지 확인한다
    PROBE_SEC = 10  # 확인 요청의 응답을 기다리는 시간

    # isReal이 아니면 어떤 경우에도 실전투자 서버에 연결하지 않는다
    def __init__(self, keys, restUrl=None, socketUrl=None, interval=1.1, timeout=10, isReal=False):
        host = REAL_HOST if isReal else MOCK_HOST
        self.modeName, self.otherName = ("실전투자", "모의투자") if isReal else ("모의투자", "실전투자")
        restUrl, socketUrl = restUrl or "https://" + host, socketUrl or "wss://{0}:10000".format(host)
        for url in (restUrl, socketUrl):
            if urlsplit(url).hostname not in (host, "127.0.0.1"):  # 127.0.0.1은 데모/테스트용 가상 서버
                raise ValueError("{0} 서버가 아닌 주소는 사용할 수 없습니다: {1}".format(self.modeName, url))

        self.appKey, self.secretKey = keys
        self.restUrl = restUrl
        self.socketUrl = socketUrl
        self.socketPaths = ["/api/websocket", "/api/dostk/websocket"]
        self.limiter = RateLimiter(interval)
        self.timeout = timeout
        self.session = None
        self.socket = None
        self.token = None
        self.tokenExpire = None
        self.tokenLock = asyncio.Lock()
        self.tokenError = None  # 마지막으로 발급을 거절당한 시각과 오류
        self.waiters = {}
        self.sendLocks = {}
        self.closing = False

        # 엔진에서 연결하는 이벤트 함수
        self.onLogin = None       # async: 실시간 서버에 로그인하기 전(접속하면 안 되는 계좌이면 KiwoomError)
        self.onConnect = None     # async: 로그인 완료
        self.onDisconnect = None  # 연결 종료
        self.onReal = None        # 실시간 데이터(type, item, values)
        self.onStatus = None      # 연결상태 안내 문구

    async def open(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout))

    async def close(self):
        self.closing = True
        if self.socket is not None:
            await self.socket.close()
        if self.token is not None:
            try:
                await self._post("/oauth2/revoke", {"appkey": self.appKey, "secretkey": self.secretKey, "token": self.token})
            except (KiwoomError, UncertainError):
                pass
        await self.session.close()

    # 반환값: (응답 body, 응답 header)
    async def _post(self, path, body, headers=None):
        try:
            async with self.session.post(self.restUrl + path, json=body, headers=headers, allow_redirects=False) as res:
                text = await res.text()
                status, resHeaders = res.status, res.headers
        except aiohttp.ClientConnectorError as e:
            raise KiwoomError("서버에 연결할 수 없습니다({0})".format(type(e).__name__)) from None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise UncertainError("응답을 받지 못했습니다({0})".format(type(e).__name__)) from None

        if status == 429:
            raise KiwoomError("허용된 요청 횟수를 초과하였습니다.", RATE_LIMIT)
        try:
            data = json.loads(text)
            code = int(data["return_code"])
        except (ValueError, KeyError, TypeError):
            # 4xx는 서버가 요청을 거절한 것이고, 그 외에는 처리되었는지 알 수 없다
            errorType = KiwoomError if 400 <= status < 500 else UncertainError
            raise errorType("알 수 없는 응답입니다(HTTP {0})".format(status)) from None

        if code != 0:
            # 상세 오류코드는 메세지 안에 [8005:...] 형태로 들어 있다
            msg = str(data.get("return_msg", "")).strip()
            detail = re.search(r"\[(\d{4})[:\]]", msg)
            code = int(detail.group(1)) if detail else code
            if code == WRONG_SERVER:
                msg += " {1} 키이면 {1} 폴더로 옮기고, {0} 키를 {0} 폴더에 넣어 주세요.".format(self.modeName, self.otherName)
            raise KiwoomError(msg or "오류코드 {0}".format(code), code)
        return data, resHeaders

    async def ensureToken(self, isNew=False):
        async with self.tokenLock:
            now = datetime.datetime.now()
            if isNew or self.token is None or now >= self.tokenExpire:
                # 동시에 기다리던 요청들이 방금 거절당한 발급을 차례로 다시 요청하지 않게 한다
                if self.tokenError is not None and time.monotonic() - self.tokenError[0] < 0.9:
                    raise KiwoomError(str(self.tokenError[1]), self.tokenError[1].code)
                try:
                    data, _ = await self._post("/oauth2/token", {
                        "grant_type": "client_credentials", "appkey": self.appKey, "secretkey": self.secretKey,
                    })
                except KiwoomError as e:
                    self.tokenError = time.monotonic(), e
                    raise
                try:
                    token, expire = data["token"], datetime.datetime.strptime(data["expires_dt"], "%Y%m%d%H%M%S")
                except (KeyError, TypeError, ValueError):
                    raise KiwoomError("접근토큰 응답을 해석할 수 없습니다.") from None
                self.token = token
                # 유효기간(24시간)이 끝나기 10분 전에 다시 발급받는다
                self.tokenExpire = max(expire - datetime.timedelta(minutes=10), now + datetime.timedelta(minutes=1))
            return self.token

    # 사용할 수 없는 토큰을 버린다(여러 요청이 동시에 실패해도 한 번만 새로 발급받는다)
    async def _dropToken(self, token, isRevoke):
        async with self.tokenLock:
            if self.token != token:
                return
            self.token = None
            if isRevoke:  # 유효기간이 남은 토큰은 폐기해야 새 IP로 발급받을 수 있다
                try:
                    await self._post("/oauth2/revoke", {"appkey": self.appKey, "secretkey": self.secretKey, "token": token})
                except (KiwoomError, UncertainError):
                    pass

    # guard: 호출한도 대기가 끝나고 실제로 보내기 직전에 다시 확인하는 함수(보내지 않을 이유를 문자열로 반환)
    async def request(self, apiId, body, guard=None, headers=None):
        for retry in range(3, -1, -1):
            await self.limiter.wait(apiId)
            try:
                token = await self.ensureToken()
            except KiwoomError as e:
                # 재발급을 거절당하면(새 IP가 등록되지 않은 경우 등) 연결을 끊는다. 다시 연결하는 간격은 점점 길어지므로 인증을 계속 요청하지 않는다
                if e.code not in (None, RATE_LIMIT) and self.socket is not None:
                    await self.socket.close()
                raise
            reason = guard() if guard is not None else None
            if reason:
                raise KiwoomError(reason)
            try:
                return await self._post(API_PATH[apiId], body, {"api-id": apiId, "authorization": "Bearer " + token, **(headers or {})})
            except KiwoomError as e:
                # 세 오류는 서버가 요청을 처리하지 않은 것이 확실하므로 다시 보내도 주문이 중복되지 않는다
                if retry == 0 or e.code not in (RATE_LIMIT, INVALID_TOKEN, CHANGED_IP):
                    raise
                if e.code != RATE_LIMIT:
                    await self._dropToken(token, e.code == CHANGED_IP)

    # 연속조회가 있는 목록을 끝까지 조회한다. info: 목록 외의 값을 담을 dict
    async def requestList(self, apiId, body, listKey, info=None):
        rows, headers = [], None
        while True:
            data, resHeaders = await self.request(apiId, body, headers=headers)
            rows.extend(data.get(listKey) or [])
            if info is not None:
                info.update({key: value for key, value in data.items() if key != listKey})
            if resHeaders.get("cont-yn") != "Y" or not resHeaders.get("next-key"):
                return rows
            headers = {"cont-yn": "Y", "next-key": resHeaders["next-key"]}

    # 주문신청(side 1:매수, 2:매도, 3:매수취소, 4:매도취소), 반환값: 주문번호
    async def order(self, side, stockCode, qty, price, orgOrderNo, guard):
        body = {"dmst_stex_tp": "KRX", "stk_cd": stockCode}
        if side in (1, 2):
            body.update({"ord_qty": str(qty), "ord_uv": str(price), "trde_tp": "0", "cond_uv": ""})  # 0: 보통(지정가)
            data, _ = await self.request("kt10000" if side == 1 else "kt10001", body, guard)
        else:
            body.update({"orig_ord_no": orgOrderNo, "cncl_qty": str(qty)})
            data, _ = await self.request("kt10003", body, guard)

        if not str(data.get("ord_no", "")).strip().isdigit():
            raise UncertainError("주문번호가 없는 응답입니다")
        return orderNo(data["ord_no"])

    # WebSocket 요청 후 같은 trnm의 응답을 기다린다
    async def call(self, message, timeout=10):
        trnm = message["trnm"]
        async with self.sendLocks.setdefault(trnm, asyncio.Lock()):
            if self.socket is None:
                raise KiwoomError("실시간 서버에 연결되어 있지 않습니다.")
            waiter = self.waiters[trnm] = asyncio.get_running_loop().create_future()
            try:
                await self.socket.send_str(json.dumps(message, ensure_ascii=False))
                data = await asyncio.wait_for(waiter, timeout)
            except asyncio.TimeoutError:
                raise KiwoomError("{0} 응답이 없습니다.".format(trnm)) from None
            except (aiohttp.ClientError, ConnectionError):
                raise KiwoomError("실시간 서버와 연결이 끊어졌습니다.") from None
            finally:
                self.waiters.pop(trnm, None)

        if int(data.get("return_code") or 0) != 0:
            raise KiwoomError(str(data.get("return_msg", "")).strip() or "{0} 오류".format(trnm), data.get("return_code"))
        return data

    # 공유기 재시작이나 절전처럼 끊어졌다는 신호 없이 회선이 멈추면 오류가 나지 않으므로, 오래 조용하면 직접 확인한다
    async def _receive(self, ws):
        try:
            return await ws.receive(timeout=self.IDLE_SEC)
        except asyncio.TimeoutError:
            await ws.send_str(json.dumps({"trnm": "CNSRLST"}))  # 응답이 있는 가벼운 요청(조건식 목록)
        try:
            return await ws.receive(timeout=self.PROBE_SEC)
        except asyncio.TimeoutError:
            raise KiwoomError("실시간 서버가 응답하지 않습니다.") from None

    # 연결이 끊어지면 다시 연결한다(1초부터 최대 60초 간격). 어떤 오류가 나도 다시 연결하는 것을 멈추지 않는다
    async def run(self):
        delay = 1
        while not self.closing:
            connectTask = None
            try:
                self.onStatus("{0} 서버에 연결하고 있습니다.".format(self.modeName))
                await self.onLogin()
                token = await self.ensureToken()
                async with self.session.ws_connect(self.socketUrl + self.socketPaths[0], max_msg_size=0,
                                                   timeout=aiohttp.ClientWSTimeout(ws_close=2)) as ws:
                    await ws.send_str(json.dumps({"trnm": "LOGIN", "token": token}))
                    await self._login(ws)
                    self.socket = ws
                    delay = 1
                    connectTask = asyncio.create_task(self.onConnect())
                    while True:
                        msg = await self._receive(ws)
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        await self._dispatch(ws, json.loads(msg.data))
                self.onStatus("{0} 서버와 연결이 끊어졌습니다. 다시 연결합니다.".format(self.modeName))
            except (KiwoomError, UncertainError) as e:
                self.onStatus("연결 실패: {0}".format(e))
            except (aiohttp.ClientError, ConnectionError, asyncio.TimeoutError, ValueError) as e:
                self.onStatus("연결 실패: {0}".format(type(e).__name__))
            except Exception as e:
                traceback.print_exc()
                self.onStatus("연결 실패: 예상하지 못한 오류입니다({0}: {1})".format(type(e).__name__, e))
            finally:
                self.socket = None
                if connectTask is not None:
                    connectTask.cancel()
                for waiter in self.waiters.values():
                    if not waiter.done():
                        waiter.set_exception(KiwoomError("실시간 서버와 연결이 끊어졌습니다."))
                self.onDisconnect()

            if not self.closing:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def _login(self, ws):
        try:
            async with asyncio.timeout(LOGIN_TIMEOUT):
                while True:
                    msg = await ws.receive()
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        raise KiwoomError("로그인 중에 연결이 끊어졌습니다.")
                    data = json.loads(msg.data)
                    if data.get("trnm") == "PING":
                        await ws.send_str(msg.data)
                    elif data.get("trnm") == "LOGIN":
                        break
        except (asyncio.TimeoutError, KiwoomError):
            self.socketPaths.reverse()  # 명세와 예제의 주소가 서로 달라, 응답이 없으면 다른 주소로 다시 시도한다
            raise
        if int(data.get("return_code") or 0) != 0:
            self.token = None  # 만료되었거나 다른 곳에서 폐기된 토큰일 수 있다
            raise KiwoomError(str(data.get("return_msg", "")).strip() or "실시간 서버 로그인 실패")

    async def _dispatch(self, ws, data):
        trnm = data.get("trnm")
        if trnm == "PING":
            await ws.send_str(json.dumps(data))
        elif trnm == "REAL":
            for row in data.get("data") or []:
                self.onReal(row.get("type"), row.get("item"), row.get("values") or {})
        elif trnm in self.waiters and not self.waiters[trnm].done():
            self.waiters[trnm].set_result(data)


# 주문번호는 조회방법에 따라 자릿수가 달라(00024, 0000024) 7자리로 통일한다
def orderNo(value):
    text = str(value or "").strip()
    return str(int(text)).zfill(7) if text.isdigit() else ""

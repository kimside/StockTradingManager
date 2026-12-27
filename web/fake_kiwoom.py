"""가상 키움 서버(데모/테스트 전용): 실제 시세나 계좌가 아니며, 127.0.0.1에서만 동작한다

REST/WebSocket 응답 형태는 키움 공식 명세를 따르고, 보유종목과 현금을 따로 계산하여 프로그램의 계산과 비교할 수 있게 한다.
"""
import asyncio
import datetime
import json
import random

from aiohttp import WSMsgType, web

from web.picker import ETF_CODES

MOCK_FEE = 0.0035
TAX = 0.002

STOCKS = {
    "100010": ("가상전자", 71200), "100020": ("가상바이오", 23450), "100030": ("가상화학", 8730), "100040": ("가상조선", 15220),
    "100050": ("가상건설", 4125), "100060": ("가상통신", 33600), "100070": ("가상게임", 12350), "100080": ("가상식품", 1874),
}
# 데모의 계좌별 종목
DEMO_STOCKS = [STOCKS, {
    "200010": ("모의반도체", 48300), "200020": ("모의제약", 9120), "200030": ("모의에너지", 27850), "200040": ("모의항공", 6340),
    "200050": ("모의물류", 13700), "200060": ("모의소재", 3215),
}, {
    "300010": ("예시로봇", 18640), "300020": ("예시금융", 41250), "300030": ("예시미디어", 5480), "300040": ("예시기계", 11930),
    "300050": ("예시유통", 2365), "300060": ("예시보안", 7790), "069500": ("예시 코스피200 ETF", 34500), "229200": ("예시 코스닥150 ETF", 13800),
}]
# 종목정보의 기본값. FakeKiwoom.details에서 종목별로 바꿀 수 있다
DETAIL = {
    "marketCap": 2e12, "auditInfo": "정상", "orderWarning": "0", "state": "증거금20%|담보대출|신용가능",
    "amount": 1e10, "range": 3.0, "surge": 5.0, "days": 80, "isHalt": False,  # 일봉: 거래대금(원), 하루 변동폭(%), 60일 상승률(%), 상장 후 일수
}


def fee(amount, rate):
    return int(amount * rate / 10) * 10


class FakeKiwoom:
    # faults: 오류상황별 발생확률(0~1)
    def __init__(self, stocks=None, cash=10000000, seed=None, faults=None, cancelMode="confirm", isAuto=False, tickSec=0.02, stepRate=0.0025, flip=0.008, bias=0.85, accountNo="8100000011", appKey="demo", feeRate=MOCK_FEE):
        self.feeRate = feeRate
        self.accountNo = accountNo
        self.appKey = appKey
        self.random = random.Random(seed)
        self.stocks = stocks or STOCKS
        self.price = {code: price for code, (name, price) in self.stocks.items()}
        self.base = dict(self.price)
        self.volume = {code: 0 for code in self.stocks}
        self.trend = {code: 0 for code in self.stocks}
        self.cash = cash
        self.holdings = {}    # {code: [수량, 매입금액합계(수수료 제외)]}
        self.orders = {}
        self.lastNo = 1000
        self.profit = 0
        self.faults = faults or {}
        self.cancelMode = cancelMode  # confirm: 접수+확인+원주문, echo: 접수+원주문(남은수량 0), silent: 접수만
        self.isAuto = isAuto
        self.tickSec = tickSec
        self.stepRate = stepRate  # 체결 1건당 최대 가격변동
        self.flip = flip          # 체결 1건당 추세가 바뀔 확률
        self.bias = bias          # 추세 방향으로 체결될 확률

        self.requests = []    # (api-id, body)
        self.trades = []      # 체결내역
        self.violations = []  # 지키지 못한 규칙
        self.sockets = {}     # {ws: 등록된 종목}
        self.conditions = [("0", "가상 급등주"), ("1", "가상 거래량")]
        self.conditionStocks = list(self.stocks)
        self.listCount = 0    # 조건식 목록을 요청받은 횟수
        self.details = {}     # {code: DETAIL에서 바꿀 값}
        self.badPaths = set()
        self.tokens = set()
        self.address = "집"         # 접속하는 PC의 공인 IP
        self.addresses = {"집"}     # 등록한 IP
        self.tokenAddress = {}      # 토큰을 발급받은 IP
        self.tokenCount = 0         # 토큰을 요청한 횟수
        self.isWrongKind = False    # 실전투자 키로 접속한 경우
        self.lastCall = {}
        self.tasks = set()

    # ------------------------------------------------------------------ 서버
    async def open(self):
        app = web.Application()
        app.router.add_post("/oauth2/token", self._token)
        app.router.add_post("/oauth2/revoke", self._revoke)
        app.router.add_post("/api/dostk/{name}", self._api)
        app.router.add_get("/api/websocket", self._socket)
        app.router.add_get("/api/dostk/websocket", self._socket)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.2)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = self.runner.addresses[0][1]
        self.restUrl, self.socketUrl = "http://127.0.0.1:{0}".format(port), "ws://127.0.0.1:{0}".format(port)
        if self.isAuto:
            self.spawn(self._market())
        return self

    async def close(self):
        for task in list(self.tasks):
            task.cancel()
        await self.dropSockets()
        await self.runner.cleanup()

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def chance(self, name):
        return self.random.random() < self.faults.get(name, 0)

    async def dropSockets(self):
        for ws in list(self.sockets):
            await ws.close()

    async def _token(self, request):
        body = await request.json()
        if body.get("appkey") != self.appKey or body.get("grant_type") != "client_credentials":
            return web.json_response({"return_code": 3, "return_msg": "인증에 실패했습니다[8001:App Key와 Secret Key 검증에 실패했습니다]"})
        if self.isWrongKind:
            return web.json_response({"return_code": 3, "return_msg": "인증에 실패했습니다[8030:투자구분(실전/모의)이 달라서 Appkey를 사용할수가 없습니다]"})
        self.tokenCount += 1
        if self.address not in self.addresses:
            return web.json_response({"return_code": 3, "return_msg": "인증에 실패했습니다[8050:IP가 등록되지 않았습니다]"})
        token = "token{0}".format(self.random.random())
        self.tokens.add(token)
        self.tokenAddress[token] = self.address
        expire = datetime.datetime.now() + datetime.timedelta(hours=24)
        return web.json_response({"return_code": 0, "return_msg": "정상적으로 처리되었습니다", "token_type": "bearer", "token": token,
                                  "expires_dt": expire.strftime("%Y%m%d%H%M%S")})

    async def _revoke(self, request):
        self.tokens.discard((await request.json()).get("token"))
        return web.json_response({"return_code": 0, "return_msg": "정상적으로 처리되었습니다"})

    async def _api(self, request):
        apiId, body = request.headers.get("api-id"), await request.json()
        fail = lambda code, msg: web.json_response({"return_code": 5, "return_msg": "{0}[{1}:{0}]".format(msg, code)})
        token = request.headers.get("authorization", "")[7:]
        if token not in self.tokens:
            return web.json_response({"return_code": 3, "return_msg": "인증에 실패했습니다[8005:Token이 유효하지 않습니다]"}, status=401)
        if self.tokenAddress[token] != self.address:
            return web.json_response({"return_code": 3, "return_msg": "인증에 실패했습니다[8010:Token을 발급받은 IP와 서비스를 요청한 IP가 동일하지 않습니다]"})
        if self.chance("rateLimit"):
            return web.json_response({"return_code": 5, "return_msg": "허용된 요청 개수를 초과하였습니다[1700:허용된 요청 개수를 초과하였습니다]"}, status=429)
        self.requests.append((apiId, body))

        isOrder = apiId.startswith("kt100")
        await asyncio.sleep(self.random.random() * self.faults.get("delay", 0))
        if isOrder and self.chance("timeoutBefore"):  # 처리하지 않고 연결을 끊는다
            request.transport.close()
            return web.Response()
        try:
            data = getattr(self, "_" + apiId)(body)
        except ValueError as e:
            return fail(2000, str(e))
        if isOrder and self.chance("timeoutAfter"):   # 처리했지만 응답을 보내지 못한다
            request.transport.close()
            return web.Response()
        if isOrder:                                   # 이벤트가 주문응답보다 먼저 도착하는 경우
            await asyncio.sleep(self.random.random() * self.faults.get("lateReply", 0))
        return web.json_response({**data, "return_code": 0, "return_msg": "정상적으로 처리되었습니다"},
                                 headers={"cont-yn": "N", "next-key": ""})

    # ------------------------------------------------------------------ 조회
    def _ka00001(self, body):
        return {"acctNo": self.accountNo}

    def _kt00004(self, body):
        return {"tot_pur_amt": str(int(sum(amount for _, amount in self.holdings.values()))).zfill(12), "stk_acnt_evlt_prst": [{
            "stk_cd": "A" + code, "stk_nm": self.stocks[code][0], "rmnd_qty": str(count).zfill(12),
            "avg_prc": str(int(amount / count)).zfill(12), "cur_prc": str(self.price[code]).zfill(12),
        } for code, (count, amount) in self.holdings.items()]}

    def reserved(self):
        return sum(int(o["left"] * o["price"] * (1 + self.feeRate)) for o in self.orders.values() if o["side"] == 1 and o["left"] > 0)

    def _kt00011(self, body):
        return {"min_ord_alow_amt": str(int(self.cash - self.reserved())).zfill(12)}

    def _ka10074(self, body):
        return {"rlzt_pl": str(int(self.profit))}

    def _ka10075(self, body):
        return {"oso": [{
            "ord_no": o["no"], "stk_cd": o["code"], "stk_nm": self.stocks[o["code"]][0], "ord_stt": "접수",
            "ord_qty": str(o["count"]), "ord_pric": str(o["price"]), "oso_qty": str(o["left"]), "orig_ord_no": "0000000",
            "io_tp_nm": "+매수" if o["side"] == 1 else "-매도",
        } for o in self.orders.values() if o["left"] > 0]}

    def _ka10095(self, body):
        return {"atn_stk_infr": [{
            "stk_cd": code, "stk_nm": self.stocks[code][0], "cur_prc": "+" + str(self.price[code]), "base_pric": str(self.base[code]),
            "flu_rt": "{0:+.2f}".format((self.price[code] / self.base[code] - 1) * 100),
        } for code in body["stk_cd"].split("|") if code in self.stocks]}

    @staticmethod
    def market(code):  # 0: 코스피, 10: 코스닥, 8: ETF
        return "8" if code in ETF_CODES else "10" if code[4] in "13579" else "0"

    def _ka10099(self, body):
        result = []
        for code, (name, _) in self.stocks.items():
            info = {**DETAIL, **self.details.get(code, {})}
            if self.market(code) == body["mrkt_tp"]:
                result.append({
                    "code": code, "name": name, "listCount": str(int(info["marketCap"] / self.base[code])).zfill(16), "auditInfo": info["auditInfo"],
                    "lastPrice": str(self.base[code]).zfill(8), "state": info["state"], "marketCode": body["mrkt_tp"], "orderWarning": info["orderWarning"],
                })
        return {"list": result}

    # 오늘 일봉은 아직 끝나지 않았으므로 자동 선정에서 빼야 한다. 바로 알 수 있도록 큰 값을 넣는다
    def _ka10081(self, body):
        info = {**DETAIL, **self.details.get(body["stk_cd"], {})}
        today, base, rows = datetime.datetime.strptime(body["base_dt"], "%Y%m%d"), self.base[body["stk_cd"]], []
        for day in range(info["days"] + 1):
            close = base * 3 if day == 0 else base if day <= 40 else base / (1 + info["surge"] / 100)
            isHalt, spread = info["isHalt"] and day <= 3, close * (0.3 if day == 0 else info["range"] / 200)
            rows.append({
                "dt": (today - datetime.timedelta(days=day)).strftime("%Y%m%d"), "cur_prc": "-{0:.0f}".format(close),
                "trde_qty": "0" if isHalt else "{0:.0f}".format(info["amount"] / close), "open_pric": "0" if isHalt else "{0:.0f}".format(close),
                "high_pric": "0" if isHalt else "+{0:.0f}".format(close + spread), "low_pric": "0" if isHalt else "-{0:.0f}".format(close - spread),
            })
        return {"stk_cd": body["stk_cd"], "stk_dt_pole_chart_qry": rows}

    # ------------------------------------------------------------------ 주문
    def _kt10000(self, body):
        return self._newOrder(1, body)

    def _kt10001(self, body):
        return self._newOrder(2, body)

    def _newOrder(self, side, body):
        code, count, price = body["stk_cd"], int(body["ord_qty"]), int(body["ord_uv"])
        if body["dmst_stex_tp"] != "KRX" or body["trde_tp"] != "0" or count <= 0 or price <= 0:
            self.violations.append("주문형식 오류 {0}".format(body))
            raise ValueError("주문 입력값 오류")
        if self.chance("reject"):
            raise ValueError("모의투자 매매제한 종목입니다")

        opened = [o for o in self.orders.values() if o["code"] == code and o["side"] == side and o["left"] > 0]
        held, amount = self.holdings.get(code, (0, 0))
        if side == 1:
            if opened:
                self.violations.append("중복 매수주문 {0}".format(code))
            if price * count * (1 + self.feeRate) > self.cash - self.reserved() + 10:
                self.violations.append("현금 초과 매수 {0}".format(code))
                raise ValueError("매수증거금이 부족합니다")
        else:
            if count > held - sum(o["left"] for o in opened):
                self.violations.append("보유수량 초과 매도 {0}: 주문 {1}, 보유 {2}, 미체결 {3}".format(
                    code, count, held, sum(o["left"] for o in opened)))
                raise ValueError("매도가능수량이 부족합니다")
            net = self.netRate(amount / held, price, count)
            if net < 1.5:
                self.violations.append("순수익 1.5% 미만 매도 {0}: {1:.3f}%".format(code, net))

        order = self._addOrder(side, code, count, price)
        if self.chance("lateReject"):
            order["left"] = 0
            self._sendOrder(order, "거부", reject="1")
            return {"ord_no": order["no"]}
        self._sendOrder(order, "접수")
        self._match(order)
        return {"ord_no": order["no"], "dmst_stex_tp": "KRX"}

    def _addOrder(self, side, code, count, price):
        self.lastNo += 1
        no = str(self.lastNo).zfill(7)
        self.orders[no] = {"no": no, "side": side, "code": code, "count": count, "price": price, "left": count, "filled": 0}
        return self.orders[no]

    def _kt10003(self, body):
        order = self.orders.get(body["orig_ord_no"])
        if order is None or order["left"] == 0 or self.chance("cancelReject"):
            raise ValueError("취소가능수량이 없습니다")
        left, order["left"] = order["left"], 0
        self.lastNo += 1
        cancel = {**order, "no": str(self.lastNo).zfill(7), "count": left, "filled": 0, "left": left}
        kind = "매수취소" if order["side"] == 1 else "매도취소"
        self._sendOrder(cancel, "접수", kind, order["no"])
        if self.cancelMode == "confirm":
            self._sendOrder({**cancel, "left": 0}, "확인", kind, order["no"])
        if self.cancelMode in ("confirm", "echo"):
            self._sendOrder(order, "접수")
        return {"ord_no": cancel["no"], "base_orig_ord_no": order["no"], "cncl_qty": str(left)}

    # 프로그램 밖(영웅문)에서 직접 신청한 주문
    def userOrder(self, side, code, count, price):
        order = self._addOrder(side, code, count, price)
        self._sendOrder(order, "접수")
        self._match(order)
        return order

    def netRate(self, averagePrice, price, count):
        buy, sell = averagePrice * count, price * count
        buy += fee(buy, self.feeRate)
        sell -= fee(sell, self.feeRate) + int(sell * TAX)
        return (sell - buy) / buy * 100

    def _match(self, order):
        price = self.price[order["code"]]
        while order["left"] > 0 and (price <= order["price"] if order["side"] == 1 else price >= order["price"]):
            if self.chance("noFill"):
                return
            count = self.random.randint(1, order["left"]) if self.chance("partial") else order["left"]
            self._fill(order, count, price)
            if order["left"] > 0:
                return

    def _fill(self, order, count, price):
        code = order["code"]
        held, amount = self.holdings.get(code, (0, 0))
        order["left"] -= count
        order["filled"] += count
        trade = {"side": order["side"], "code": code, "count": count, "price": price}
        if order["side"] == 1:
            self.cash -= count * price + fee(count * price, self.feeRate)
            self.holdings[code] = (held + count, amount + count * price)
        else:
            averagePrice = amount / held
            trade["net"] = self.netRate(averagePrice, price, order["count"])
            sell = count * price - fee(count * price, self.feeRate) - int(count * price * TAX)
            self.cash += sell
            self.profit += sell - averagePrice * count - fee(averagePrice * count, self.feeRate)
            if held > count:
                self.holdings[code] = (held - count, amount - averagePrice * count)
            else:
                del self.holdings[code]
        self.trades.append(trade)
        self._sendOrder(order, "체결", price=price, count=count)
        self._sendBalance(code, order["side"], price)
        if self.chance("duplicate"):
            self._sendOrder(order, "체결", price=price, count=count)

    # ------------------------------------------------------------------ WebSocket
    async def _socket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type != WSMsgType.TEXT or request.path in self.badPaths:
                continue
            data = json.loads(msg.data)
            trnm = data["trnm"]
            reply = {"trnm": trnm, "return_code": 0, "return_msg": ""}
            if trnm == "LOGIN":
                if data["token"] not in self.tokens:
                    await ws.send_json({**reply, "return_code": 8005, "return_msg": "Token이 유효하지 않습니다"})
                    break
                await ws.send_json(reply)
                self.sockets[ws] = set()
                await ws.send_json({"trnm": "PING"})
                continue
            if ws not in self.sockets:
                break
            for row in data.get("data", []):
                items = {(kind, item) for kind in row["type"] for item in row["item"]}
                self.sockets[ws] = self.sockets[ws] | items if trnm == "REG" else self.sockets[ws] - items
                if len(self.sockets[ws]) > 203:
                    self.violations.append("실시간 등록 한도 초과")
            if trnm == "PING":
                self.pong = True
                continue
            if trnm == "CNSRLST":
                self.listCount += 1
                reply["data"] = [list(row) for row in self.conditions]
            elif trnm == "CNSRREQ":
                reply.update({"seq": data["seq"], "data": [{"jmcode": "A" + code} for code in self.conditionStocks]})
            await ws.send_json(reply)
        self.sockets.pop(ws, None)
        return ws

    def send(self, kind, item, values):
        text = json.dumps({"trnm": "REAL", "data": [{"type": kind, "name": "", "item": item, "values": values}]}, ensure_ascii=False)
        for ws, items in list(self.sockets.items()):
            if ((kind, item) in items or (kind, "") in items or kind == "02") and not ws.closed:
                self.spawn(self._send(ws, text))

    async def _send(self, ws, text):
        try:
            await ws.send_str(text)
        except ConnectionError:
            pass  # 보내는 도중에 연결이 끊어졌다

    def _sendOrder(self, order, status, kind=None, orgNo="0000000", price=0, count=0, reject="0"):
        self.send("00", order["code"], {
            "9201": "0000000000", "9203": order["no"], "9001": "A" + order["code"], "913": status, "302": self.stocks[order["code"]][0],
            "900": str(order["count"]), "901": str(order["price"]), "902": str(order["left"]), "904": orgNo,
            "905": kind or ("+매수" if order["side"] == 1 else "-매도"), "908": datetime.datetime.now().strftime("%H%M%S"),
            "910": str(price or ""), "911": str(order["filled"] or ""), "914": str(price or ""), "915": str(count or ""), "919": reject, "920": "",
        })

    def _sendBalance(self, code, side, price):
        held, amount = self.holdings.get(code, (0, 0))
        self.send("04", code, {
            "9201": "0000000000", "9001": "A" + code, "302": self.stocks[code][0], "10": "-" + str(price), "930": str(held),
            "931": str(int(amount / held)) if held else "0", "933": str(held), "946": "2" if side == 1 else "1",
        })

    # ------------------------------------------------------------------ 시세
    # volume: +매수체결, -매도체결
    def trade(self, code, price, volume):
        self.price[code] = price
        self.volume[code] += abs(volume)
        self.send("0B", code, {
            "20": datetime.datetime.now().strftime("%H%M%S"), "10": "{0:+d}".format(price if price >= self.base[code] else -price),
            "11": "{0:+d}".format(price - self.base[code]), "12": "{0:+.2f}".format((price / self.base[code] - 1) * 100),
            "13": str(self.volume[code]), "15": "{0:+d}".format(volume), "228": "100.00", "9081": "1",
        })
        for order in list(self.orders.values()):
            if order["code"] == code and order["left"] > 0:
                self._match(order)

    # 상승/하락 구간이 번갈아 나오는 임의의 시세. 기준가의 45~160% 안에서 움직인다
    async def _market(self):
        while True:
            await asyncio.sleep(self.tickSec)
            for code in self.stocks:
                if self.random.random() < 0.5:
                    self.step(code)
            if self.chance("drop"):
                await self.dropSockets()

    def step(self, code):
        rate = self.price[code] / self.base[code]
        if self.random.random() < self.flip or self.trend[code] == 0:
            self.trend[code] = self.random.choice((-1, 1))
        if rate < 0.45 or rate > 1.6:
            self.trend[code] = 1 if rate < 1 else -1
        isBuy = self.random.random() < (self.bias if self.trend[code] > 0 else 1 - self.bias)
        change = self.random.random() * self.stepRate * (1 if isBuy else -1)
        price = max(100, round(self.price[code] * (1 + change)))
        self.trade(code, price, self.random.randint(1, 50) * (1 if isBuy else -1))

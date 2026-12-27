import asyncio
import tempfile
import time

from web.engine import TradeEngine
from web.fake_kiwoom import FakeKiwoom
from web.kiwoom_rest import KiwoomClient

CODE = "100010"
ALWAYS = {"vRunStartTime": "0000", "vRunEndTime": "2359"}


async def until(check, timeout=8, message="기다리던 상태가 되지 않았습니다"):
    limit = time.monotonic() + timeout
    while not check():
        if time.monotonic() > limit:
            raise AssertionError(message)
        await asyncio.sleep(0.005)


class Bench:
    """가상 서버와 매매엔진을 함께 실행한다"""

    def __init__(self, dataDir=None, settings=None, engineTimes=None, clientOptions=None, isReal=False, **serverOptions):
        self.isReal = isReal
        if isReal:
            serverOptions["feeRate"] = TradeEngine.REAL_FEE_RATE
        self.temp = tempfile.TemporaryDirectory() if dataDir is None else None
        self.dataDir = dataDir or self.temp.name
        self.settings = {**ALWAYS, **(settings or {})}
        self.engineTimes = {"UNCERTAIN_SEC": 0.3, "CONFIRM_SEC": 0.6, "BALANCE_SEC": 0.4, "SETTLE_SEC": 0.05, **(engineTimes or {})}
        self.clientOptions = clientOptions or {}
        self.server = FakeKiwoom(**serverOptions)

    async def __aenter__(self):
        await self.server.open()
        await self.startEngine()
        return self

    async def startEngine(self):
        self.engine = TradeEngine(self.dataDir, isReal=self.isReal)
        for key, value in self.engineTimes.items():
            setattr(self.engine, key, value)
        self.engine.applySettings(self.settings)
        self.client = KiwoomClient(("demo", "demo"), self.server.restUrl, self.server.socketUrl,
                                   **{"interval": 0, "timeout": 2, "isReal": self.isReal, **self.clientOptions})
        await self.engine.open(self.client)
        await until(lambda: self.engine.ready and self.engine.conditions)
        return self.engine

    async def __aexit__(self, *_):
        await self.engine.close()
        await self.server.close()
        if self.temp is not None:
            self.temp.cleanup()

    async def run(self, seq="0"):
        await self.engine.start(seq, self.isReal)
        await until(lambda: ("0B", CODE) in next(iter(self.server.sockets.values())) and CODE in self.engine.stockNames)

    # 같은 가격의 체결을 여러 번 보내 순간체결강도를 만든다
    async def ticks(self, price, volume, count=110, code=CODE):
        for _ in range(count):
            self.server.trade(code, price, volume)
        await asyncio.sleep(0.05)

    def orders(self, apiId):
        return [body for sentId, body in self.server.requests if sentId == apiId]

    # 프로그램의 잔고/미체결/현금이 서버와 같은지 비교한다
    def difference(self):
        engine, server = self.engine, self.server
        mine = {code: row["stockCount"] for code, row in engine.twMyStocks.rows.items()}
        real = {code: count for code, (count, _) in server.holdings.items()}
        myOrders = {no: row["missCount"] for no, row in engine.twChejanStocks.rows.items()}
        realOrders = {no: row["left"] for no, row in server.orders.items() if row["left"] > 0}
        result = []
        if mine != real:
            result.append("보유종목 {0} != {1}".format(mine, real))
        if myOrders != realOrders:
            result.append("미체결 {0} != {1}".format(myOrders, realOrders))
        if engine.inflight or engine.myStrategy.orderInfo or engine.myStrategy.orderQueue:
            result.append("끝나지 않은 주문 {0} {1}".format(engine.inflight, engine.myStrategy.orderQueue))
        if abs(engine.cash - server.cash) > 10 * len(server.trades) + 50:
            result.append("현금 {0} != {1}".format(engine.cash, server.cash))
        return result

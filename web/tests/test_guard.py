"""서버의 잔고나 인증이 정상이 아닐 때의 동작: 매수는 멈추고, 매도는 계속하고, 확인되면 스스로 이어서 매매한다"""
import asyncio
import tempfile
import unittest

from web.engine import TradeEngine
from web.kiwoom_rest import KiwoomClient
from web.tests.helper import CODE, Bench, until

STOCKS = {"1000{0}0".format(idx): ("가상{0}".format(idx), 10000) for idx in range(1, 9)}
FAST = {"SYNC_SEC": 0.4, "RECHECK_SEC": 0.1}


class GuardBench(Bench):
    def __init__(self, *args, engineTimes=None, **options):
        super().__init__(*args, engineTimes={**FAST, **(engineTimes or {})}, **{"stocks": STOCKS, **options})

    async def run(self, seq="0"):
        await self.engine.start(seq)
        await until(lambda: len(self.engine.registered) == len(STOCKS) and len(self.engine.stockNames) == len(STOCKS))

    async def buy(self):
        await self.run()
        await self.ticks(10000, 10, 60)
        await until(lambda: CODE in self.server.holdings and not self.difference())

    async def sell(self):
        for _ in range(40):
            if CODE not in self.server.holdings:
                break
            await self.ticks(10300, -10)
        await until(lambda: CODE not in self.server.holdings and CODE not in self.engine.twMyStocks.rows)

    # 모든 종목에 매수 신호를 만든다
    async def signals(self, times=4):
        for _ in range(times):
            for code in STOCKS:
                await self.ticks(10000, 10, 60, code)

    def reply(self, change):
        real = self.server._kt00004
        self.server._kt00004 = lambda body: change(real(body))

    def messages(self, word):
        return [row["message"] for row in self.engine.logs if word in row["message"]]


class BalanceTest(unittest.IsolatedAsyncioTestCase):
    # 보유종목을 알려주지 않는 응답이 계속되면 다른 종목도, 추가매수도 사지 않지만 매도는 한다
    async def checkBlocked(self, change):
        async with GuardBench() as b:
            await b.buy()
            b.reply(change)
            await until(lambda: b.engine.buyBlock)
            await b.signals()
            await b.ticks(8900, 10)
            self.assertEqual(len(b.orders("kt10000")), 1)
            self.assertEqual(b.engine.twMyStocks.rows[CODE]["stockCount"], 4)
            self.assertTrue(b.engine.getSummary()["status"]["isBlocked"])
            self.assertIn("매수를 멈췄습니다", b.engine.getSummary()["status"]["message"])

            await b.sell()
            self.assertTrue(all(row["net"] >= 1.5 for row in b.server.trades if row["side"] == 2))
            self.assertEqual(b.server.violations, [])

    async def test_list_and_total_missing(self):
        await self.checkBlocked(lambda data: {})

    async def test_list_empty_but_total_exists(self):
        await self.checkBlocked(lambda data: {**data, "stk_acnt_evlt_prst": []})

    # 합계까지 0이어도 판 돈이 들어오지 않았다면 믿지 않는다
    async def test_all_zero(self):
        await self.checkBlocked(lambda data: {"tot_pur_amt": "000000000000", "stk_acnt_evlt_prst": []})

    # 보유 기록이 없는 첫 실행이라도, 목록은 비었는데 총매입금액이 있으면 사지 않는다. 다시 시작해도 마찬가지이다
    async def test_first_run_with_broken_list(self):
        async with GuardBench() as b:
            await b.engine.close()
            b.server.holdings[CODE] = (4, 40000)
            b.engineTimes["RECHECK_COUNT"] = 1
            b.reply(lambda data: {**data, "stk_acnt_evlt_prst": []})
            b.dataDir += "/new"
            await b.startEngine()
            for _ in range(2):
                await b.run()
                await b.signals(1)
                await b.engine.stop()
            self.assertEqual(b.orders("kt10000"), [])
            self.assertTrue(b.engine.buyBlock)

    async def test_recovers_after_one_wrong_reply(self):
        async with GuardBench() as b:
            await b.buy()
            await b.ticks(8900, 10)
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 12 and not b.difference())
            real, wrong = b.server._kt00004, []

            def reply(body):
                if wrong:
                    return real(body)
                wrong.append(1)
                return {"tot_pur_amt": "0", "stk_acnt_evlt_prst": []}
            b.server._kt00004 = reply
            await until(lambda: wrong and b.messages("매수를 다시 할 수 있습니다"))
            self.assertEqual(b.engine.buyBlock, "")
            self.assertEqual(b.engine.appSettings.myStrategy[CODE]["tsAddBuy"], 1)  # 추가매수 기록이 지워지지 않는다
            self.assertEqual(b.difference(), [])
            await b.ticks(7900, 10)
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 36)

    # 연결이 끊어진 동안 영웅문에서 직접 매도하면, 확인한 뒤에 다른 종목을 살 수 있다
    async def sellOutside(self, b, count):
        await b.server.dropSockets()
        await until(lambda: not b.engine.ready)
        held, amount = b.server.holdings[CODE]
        b.server.cash += count * 10000
        if held > count:
            b.server.holdings[CODE] = (held - count, amount - amount / held * count)
        else:
            del b.server.holdings[CODE]

    async def test_sold_outside(self):
        async with GuardBench() as b:
            await b.buy()
            await self.sellOutside(b, 4)
            await until(lambda: b.engine.ready)
            self.assertIn(CODE, b.engine.twMyStocks.rows)
            await until(lambda: CODE not in b.engine.twMyStocks.rows)
            self.assertEqual(b.engine.buyBlock, "")
            await until(lambda: len(b.engine.registered) == len(STOCKS))
            await b.signals(1)
            await until(lambda: len(b.server.holdings) == 1 and not b.difference())

    async def test_partly_sold_outside(self):
        async with GuardBench() as b:
            await b.buy()
            await self.sellOutside(b, 1)
            await until(lambda: b.engine.buyBlock)
            await until(lambda: not b.engine.buyBlock)
            self.assertEqual(b.engine.twMyStocks.rows[CODE]["stockCount"], 3)
            self.assertEqual(b.difference(), [])

    # 판 돈이 확인되지 않으면(모의계좌를 새로 만든 경우 등) 사용자가 다시 시작해야 받아들인다
    async def test_user_confirms(self):
        async with GuardBench() as b:
            await b.buy()
            del b.server.holdings[CODE]
            await until(lambda: "다시 눌러" in b.engine.buyBlock)
            await asyncio.sleep(1)
            self.assertIn(CODE, b.engine.twMyStocks.rows)
            await b.engine.stop()
            self.assertIn("다시 눌러", b.engine.getSummary()["status"]["message"])
            await b.engine.start("0")
            await until(lambda: not b.engine.buyBlock)
            self.assertEqual(b.difference(), [])

    # 취소된 매수주문의 돈을 판 돈으로 착각하지 않는다
    async def test_cancelled_buy_is_not_proceeds(self):
        async with GuardBench(settings={"vOrderCancelSecActive": False}) as b:
            await b.buy()
            b.server.faults = {"noFill": 1}
            await b.ticks(8900, 10)
            await until(lambda: b.engine.twChejanStocks.rows and not b.engine.inflight)
            order = [o for o in b.server.orders.values() if o["left"] > 0][0]
            order["left"] = 0
            b.reply(lambda data: {"tot_pur_amt": "0", "stk_acnt_evlt_prst": []})
            await until(lambda: "다시 눌러" in b.engine.buyBlock)
            await asyncio.sleep(0.5)
            self.assertIn(CODE, b.engine.twMyStocks.rows)

    # 방금 매도한 종목이 서버의 잔고에 잠시 남아 있었더라도 매수를 멈추지 않는다
    async def test_late_balance_after_sell(self):
        async with GuardBench() as b:
            await b.buy()
            old, late = b.server._kt00004({}), []
            real = b.server._kt00004
            await b.sell()

            def reply(body):
                late.append(1)
                return old if len(late) == 1 else real(body)
            b.server._kt00004 = reply
            await until(lambda: len(late) >= 3)
            await until(lambda: not b.difference())
            self.assertEqual(b.messages("매도한 기록이 없는데"), [])

    # 프로그램을 다시 실행한 직후의 응답도 확인한다
    async def test_wrong_reply_after_restart(self):
        with tempfile.TemporaryDirectory() as dataDir:
            async with GuardBench(dataDir) as b:
                await b.buy()
                await b.ticks(8900, 10)
                await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 12)
                await b.engine.close()
                real = b.server._kt00004
                b.reply(lambda data: {})
                await b.startEngine()
                await b.run()
                await b.signals(2)
                self.assertEqual(len(b.orders("kt10000")), 2)
                b.server._kt00004 = real
                await until(lambda: not b.engine.buyBlock)
                self.assertEqual(b.engine.appSettings.myStrategy[CODE]["tsAddBuy"], 1)
                self.assertEqual(b.difference(), [])


class UnknownOrderTest(unittest.IsolatedAsyncioTestCase):
    # 체결 알림도 잔고도 오지 않으면 매수주문 3건에서 멈추고, 사용자가 다시 시작하면 이어서 산다
    async def test_stops_after_three_unknown_buys(self):
        async with GuardBench(settings={"vTradeMaxCount": 1}) as b:
            await b.run()
            b.engine.myStrategy.REJECT_WAIT_SEC = 0
            sends = b.server._sendOrder, b.server._sendBalance
            b.server._sendOrder = b.server._sendBalance = lambda *args, **options: None
            b.reply(lambda data: {"tot_pur_amt": "0", "stk_acnt_evlt_prst": []})
            for _ in range(20):
                await b.signals(1)
                await asyncio.sleep(0.05)
            self.assertEqual(len(b.orders("kt10000")), 3)
            self.assertIn("결과를 연속으로 확인하지 못해", b.engine.buyBlock)

            b.server._sendOrder, b.server._sendBalance = sends
            await b.engine.stop()
            await b.engine.start("0")
            self.assertEqual(b.engine.buyBlock, "")

    # 대기시간이 지나 스스로 취소한 주문은 취소 알림을 받지 못해도 세지 않는다
    async def test_own_cancel_is_not_counted(self):
        async with GuardBench(faults={"noFill": 1}, cancelMode="silent", settings={"vOrderCancelSec": 3}, engineTimes={"CONFIRM_SEC": 0.1}) as b:
            b.engine.appSettings.vOrderCancelSec = 0.2
            b.engine.myStrategy.REJECT_WAIT_SEC = 0
            await b.run()
            for count in range(1, 5):
                await b.signals(1)
                await until(lambda: len(b.orders("kt10003")) >= count and not b.engine.twChejanStocks.rows)
                b.engine.appSettings.orderList.clear()
            self.assertEqual(b.engine.unknownBuy, 0)
            self.assertEqual(b.engine.buyBlock, "")


class AddressTest(unittest.IsolatedAsyncioTestCase):
    # 실행중에 공인 IP가 바뀌면, 새 IP를 등록한 뒤 다시 실행하지 않아도 이어서 매매한다
    async def test_address_changed_while_running(self):
        async with GuardBench() as b:
            await b.buy()
            old, count = set(b.server.tokens), b.server.tokenCount
            b.server.address = "바뀐 IP"
            await until(lambda: not b.engine.connected)
            await asyncio.sleep(1.5)
            self.assertLessEqual(b.server.tokenCount - count, 3)  # 등록하기 전에는 인증을 계속 요청하지 않는다
            self.assertTrue(b.messages("8050"))
            self.assertEqual(b.server.tokens & old, set())        # 유효기간이 남은 토큰은 폐기한다

            b.server.addresses.add("바뀐 IP")
            await until(lambda: b.engine.ready and len(b.engine.registered) == len(STOCKS), 10)
            self.assertEqual(b.difference(), [])
            await b.ticks(8900, 10)
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 12)
            self.assertEqual(len(b.orders("kt10000")), 2)

    # 새 IP를 미리 등록해 두었다면 연결을 끊지 않고 토큰만 한 번 새로 받는다
    async def test_registered_address(self):
        async with GuardBench() as b:
            await b.buy()
            count = b.server.tokenCount
            b.server.addresses.add("바뀐 IP")
            b.server.address = "바뀐 IP"
            await b.ticks(8900, 10)
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 12)
            await until(lambda: not b.difference())
            self.assertEqual(b.server.tokenCount - count, 1)
            self.assertEqual(len(b.orders("kt10000")), 2)
            self.assertTrue(b.engine.ready)

    # 처음부터 IP가 등록되지 않았다면, 등록한 뒤에 계좌번호까지 확인하고 연결한다
    async def test_unregistered_address(self):
        b = GuardBench()
        b.server.addresses.clear()
        await b.server.open()
        engine = b.engine = TradeEngine(b.dataDir, "file")
        await engine.open(KiwoomClient(("demo", "demo"), b.server.restUrl, b.server.socketUrl, interval=0, timeout=2))
        try:
            await until(lambda: b.messages("8050"))
            self.assertEqual(engine.accountNo, "")
            b.server.addresses.add("집")
            await until(lambda: engine.ready)
            self.assertEqual(engine.accountNo, b.server.accountNo)
        finally:
            await b.__aexit__()


if __name__ == "__main__":
    unittest.main()

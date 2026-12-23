import asyncio
import os
import tempfile
import time
import unittest

from web.kiwoom_rest import KiwoomClient, KiwoomError, loadKeys
from web.store import AppSettings
from web.tests.helper import CODE, Bench, until

ONE = {CODE: ("가상전자", 10000)}


class EngineTest(unittest.IsolatedAsyncioTestCase):
    async def buy(self, b):
        await b.run()
        await b.ticks(10000, 10, 60)
        await until(lambda: CODE in b.server.holdings and CODE in b.engine.twMyStocks.rows)
        await until(lambda: not b.difference())

    async def test_buy_add_and_sell(self):
        async with Bench(stocks=ONE) as b:
            await self.buy(b)
            self.assertEqual(b.server.holdings[CODE][0], 4)
            self.assertEqual(len(b.orders("kt10000")), 1)

            await b.ticks(9300, 10)            # -7%대: 추가매수하지 않는다
            self.assertEqual(len(b.orders("kt10000")), 1)
            await b.ticks(8900, 10)            # -10% 이하: 보유수량의 2배 추가매수
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 12)
            self.assertEqual(b.engine.appSettings.myStrategy[CODE]["tsAddBuy"], 1)
            await b.ticks(8900, 10)
            self.assertEqual(len(b.orders("kt10000")), 2)

            await b.ticks(9300, -10)           # 손익분기 부근: 매도하지 않는다
            self.assertEqual(b.orders("kt10001"), [])
            await b.ticks(9500, -10)           # 목표수익율 이상: 30% 분할매도
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 9)
            await b.ticks(9500, -10)           # 이후 나머지 전량매도
            await until(lambda: CODE not in b.server.holdings and CODE not in b.engine.twMyStocks.rows)
            self.assertTrue(all(row["net"] >= 1.5 for row in b.server.trades if row["side"] == 2))
            self.assertNotIn(CODE, b.engine.appSettings.myStrategy)
            await b.ticks(9500, 10)            # 당일 재매수금지
            self.assertEqual(len(b.orders("kt10000")), 2)
            await until(lambda: not b.difference())
            self.assertEqual(b.server.violations, [])

    async def test_never_sells_at_loss(self):
        async with Bench(stocks=ONE, settings={"vtsTouchDivideBuyActive": False}) as b:
            await self.buy(b)
            for price in (9900, 9000, 7000, 3000, 9900, 10150):
                await b.ticks(price, -10)
            self.assertEqual(b.orders("kt10001"), [])
            self.assertEqual(b.server.holdings[CODE][0], 4)

    async def test_add_buy_without_cash_keeps_holding(self):
        async with Bench(stocks=ONE, settings={"vCapitalLimit": 50000}) as b:
            await self.buy(b)
            await b.ticks(5000, 10)
            await b.ticks(3000, 10)
            total = sum(row["price"] * row["count"] for row in b.server.trades)
            self.assertLessEqual(total, 50000)
            self.assertEqual(b.orders("kt10001"), [])

    async def test_event_before_response(self):
        async with Bench(stocks=ONE, faults={"lateReply": 0.3}, seed=3) as b:
            await self.buy(b)
            self.assertEqual(list(b.engine.orderTags.values()), ["3001"])
            self.assertEqual(b.difference(), [])

    async def test_reject_waits_and_frees_slot(self):
        async with Bench(stocks=ONE, faults={"reject": 1}) as b:
            await b.run()
            await b.ticks(10000, 10, 60)
            await until(lambda: b.orders("kt10000") and not b.engine.inflight)
            await b.ticks(10000, 10, 100)
            self.assertEqual(len(b.orders("kt10000")), 1)
            self.assertEqual(b.engine.myStrategy.getTradeStocks(), set())
            self.assertEqual(b.engine.myStrategy.orderQueue, set())

    async def test_late_reject(self):
        async with Bench(stocks=ONE, faults={"lateReject": 1}) as b:
            await b.run()
            await b.ticks(10000, 10, 60)
            await until(lambda: b.orders("kt10000") and not b.engine.inflight and not b.engine.twChejanStocks.rows)
            await b.ticks(10000, 10, 100)
            self.assertEqual(len(b.orders("kt10000")), 1)
            self.assertEqual(b.engine.myStrategy.getTradeStocks(), set())

    async def test_no_response_but_accepted(self):
        for faults in ({"timeoutAfter": 1}, {"timeoutAfter": 1, "noFill": 1}):
            with self.subTest(faults=faults):
                async with Bench(stocks=ONE, faults=faults, settings={"vOrderCancelSecActive": False}) as b:
                    await b.run()
                    await b.ticks(10000, 10, 60)
                    await until(lambda: b.orders("kt10000"))
                    await b.ticks(10000, 10, 60)
                    await until(lambda: not b.difference())
                    await b.ticks(10000, 10, 60)
                    self.assertEqual(len(b.orders("kt10000")), 1)

    async def test_no_response_and_no_events(self):
        # 이벤트도 받지 못한 경우: 서버의 미체결 목록으로 확인한다
        async with Bench(stocks=ONE, faults={"timeoutAfter": 1, "noFill": 1}, settings={"vOrderCancelSecActive": False}) as b:
            b.server._sendOrder = lambda *args, **kwargs: None
            await b.run()
            await b.ticks(10000, 10, 60)
            await until(lambda: b.engine.twChejanStocks.rows and not b.engine.inflight)
            self.assertEqual(list(b.engine.orderTags.values()), ["3001"])
            self.assertEqual(b.difference(), [])

    async def test_no_response_and_not_accepted(self):
        async with Bench(stocks=ONE, faults={"timeoutBefore": 1}) as b:
            await b.run()
            await b.ticks(10000, 10, 60)
            await until(lambda: b.orders("kt10000") and not b.engine.inflight)
            self.assertEqual(b.difference(), [])
            self.assertEqual(b.engine.myStrategy.getTradeStocks(), set())

    async def test_auto_cancel(self):
        for mode in ("confirm", "echo", "silent"):
            with self.subTest(mode=mode):
                async with Bench(stocks=ONE, faults={"noFill": 1}, cancelMode=mode, settings={"vOrderCancelSec": 3}) as b:
                    await b.run()
                    await b.ticks(10000, 10, 60)
                    await until(lambda: b.engine.twChejanStocks.rows)
                    started = time.monotonic()
                    await until(lambda: not b.engine.twChejanStocks.rows)
                    self.assertGreater(time.monotonic() - started, 2.9)
                    self.assertEqual(len(b.orders("kt10003")), 1)
                    self.assertEqual(b.engine.appSettings.orderList, set())
                    await until(lambda: not b.difference())

    async def test_partial_add_buy_then_cancel(self):
        async with Bench(stocks=ONE, settings={"vOrderCancelSec": 3}) as b:
            await self.buy(b)
            b.server.faults = {"noFill": 1}
            await b.ticks(8900, 10)
            await until(lambda: b.engine.twChejanStocks.rows)
            order = [o for o in b.server.orders.values() if o["left"] > 0][0]
            b.server._fill(order, 3, 8900)
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 7)
            await until(lambda: not b.engine.twChejanStocks.rows)
            self.assertEqual(b.engine.appSettings.myStrategy[CODE]["tsAddBuy"], 1)
            self.assertEqual(b.engine.myStrategy.addBuyBase, {})
            await until(lambda: not b.difference())

    async def test_cancel_rejected_order_is_retried(self):
        async with Bench(stocks=ONE, faults={"noFill": 1, "cancelReject": 1}, settings={"vOrderCancelSec": 3}) as b:
            b.engine.myStrategy.REJECT_WAIT_SEC = 1
            await b.run()
            await b.ticks(10000, 10, 60)
            await until(lambda: len(b.orders("kt10003")) == 1)
            b.server.faults["cancelReject"] = 0
            await until(lambda: not b.engine.twChejanStocks.rows)

    async def test_user_order_is_not_cancelled(self):
        async with Bench(stocks=ONE, settings={"vOrderCancelSec": 3}, faults={"noFill": 1}) as b:
            await b.run()
            b.server.userOrder(1, CODE, 2, 9000)
            await until(lambda: b.engine.twChejanStocks.rows)
            await asyncio.sleep(4)
            self.assertEqual(b.orders("kt10003"), [])
            await b.ticks(10000, 10, 60)  # 직접 주문한 종목도 매수 진행중으로 본다
            self.assertEqual(b.orders("kt10000"), [])

    async def test_max_stock_count(self):
        async with Bench(settings={"vTradeMaxCount": 2, "vBuyAmountValue": 80000}) as b:
            await b.run()
            for _ in range(60):
                for code in b.server.stocks:
                    b.server.trade(code, b.server.price[code], 10)
            await asyncio.sleep(1)
            self.assertEqual(len(b.server.holdings), 2)
            await b.ticks(b.server.price["100020"], 10, 60, "100020")
            self.assertEqual(len(b.server.holdings), 2)

    async def test_disconnect_and_missed_fill(self):
        async with Bench(stocks=ONE, faults={"noFill": 1}, settings={"vOrderCancelSecActive": False}) as b:
            await b.run()
            await b.ticks(10000, 10, 60)
            await until(lambda: b.engine.twChejanStocks.rows)
            await b.server.dropSockets()
            await until(lambda: not b.engine.ready)
            order = [o for o in b.server.orders.values() if o["left"] > 0][0]
            b.server._fill(order, order["left"], 10000)
            await until(lambda: b.engine.ready)
            self.assertEqual(b.difference(), [])
            self.assertEqual(b.engine.myStrategy.newBuying, set())
            await until(lambda: ("0B", CODE) in next(iter(b.server.sockets.values())))

    async def test_restart_keeps_state(self):
        with tempfile.TemporaryDirectory() as dataDir:
            async with Bench(dataDir, stocks=ONE) as b:
                await self.buy(b)
                await b.ticks(8900, 10)
                await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 12)
                await b.engine.close()
                engine = await b.startEngine()
                self.assertFalse(engine.myStrategy.isRun)  # 다시 실행해도 자동으로 매매를 시작하지 않는다
                self.assertEqual(engine.appSettings.myStrategy[CODE]["tsAddBuy"], 1)
                self.assertEqual({code for code, _ in engine.appSettings.orderList}, {CODE})
                self.assertEqual(b.difference(), [])

    async def test_new_day_clears_ban_list(self):
        async with Bench(stocks=ONE) as b:
            await self.buy(b)
            self.assertEqual(len(b.engine.appSettings.orderList), 1)
            b.engine.today = "2000-01-01"
            await until(lambda: b.engine.appSettings.orderList == set())
            self.assertIn(CODE, b.engine.twMyStocks.rows)

    async def test_stop_blocks_waiting_order(self):
        # 호출한도 때문에 기다리던 주문은 정지하면 보내지 않는다
        async with Bench(stocks=ONE, clientOptions={"interval": 0.6}) as b:
            await b.run()
            await b.client.limiter.wait("kt10000")
            await b.ticks(10000, 10, 60)
            self.assertEqual(len(b.engine.inflight), 1)
            await b.engine.stop()
            await until(lambda: not b.engine.inflight)
            self.assertEqual(b.orders("kt10000"), [])
            self.assertEqual(b.engine.appSettings.orderList, set())

    async def test_socket_path_fallback(self):
        b = Bench(stocks=ONE)
        b.server.badPaths.add("/api/websocket")
        await b.server.open()
        import web.kiwoom_rest as module
        original, module.LOGIN_TIMEOUT = module.LOGIN_TIMEOUT, 0.3
        try:
            await b.startEngine()
            self.assertEqual(b.client.socketPaths[0], "/api/dostk/websocket")
            self.assertTrue(b.server.pong)  # PING을 그대로 돌려보낸다
        finally:
            module.LOGIN_TIMEOUT = original
            await b.__aexit__()

    async def test_expired_token_is_renewed(self):
        async with Bench(stocks=ONE) as b:
            b.server.tokens.clear()
            await self.buy(b)
            self.assertEqual(len(b.orders("kt10000")), 1)

    async def test_settings_apply_while_running(self):
        async with Bench(stocks=ONE) as b:
            await self.buy(b)
            b.engine.applySettings({"vtsTargetLoss": -20.0, "vTradeMaxCount": 3})
            self.assertTrue(b.engine.myStrategy.isRun)
            self.assertEqual((b.engine.myStrategy.tsLossRate, b.engine.myStrategy.tradeMaxCount), (-20.0, 3))
            await b.ticks(8900, 10)
            self.assertEqual(len(b.orders("kt10000")), 1)


class SafetyTest(unittest.TestCase):
    def test_only_mock_server(self):
        for url in ("https://api.kiwoom.com", "https://mockapi.kiwoom.com.example.com", "https://example.com"):
            with self.assertRaises(ValueError):
                KiwoomClient(("a", "b"), restUrl=url)
            with self.assertRaises(ValueError):
                KiwoomClient(("a", "b"), socketUrl=url.replace("https", "wss"))

    def test_settings_validation(self):
        settings = AppSettings()
        for values in ({"vtsTargetProfit": 1.0}, {"vtsTargetLoss": 5}, {"vTradeMaxCount": 0}, {"vRunStartTime": "9:00"},
                       {"vBuyRate": "yes"}, {"없는설정": 1}, {"vBuyAmountValue": "nan"}):
            with self.assertRaises(ValueError, msg=str(values)):
                settings.apply(values)

    def loadKeys(self, files):
        with tempfile.TemporaryDirectory() as keyDir:
            for name, text in files.items():
                with open(os.path.join(keyDir, name), "w", encoding="utf-8") as fileData:
                    fileData.write(text)
            return loadKeys(keyDir)

    def test_load_keys(self):
        self.assertEqual(self.loadKeys({}), ({}, []))
        keys, notices = self.loadKeys({
            "1_appkey.txt": "KEY1\n", "1_appsecret.txt": "\ufeffSECRET1", "2_appkey.txt": "KEY2", "2_secretkey.txt": "SECRET2",
            "Kim_appkey.txt": "KEY3", "kim_AppSecret.TXT": "SECRET3", "appkey.txt": "KEY4", "appsecret.txt": "SECRET4", "memo.md": "x",
        })
        self.assertEqual(keys, {"1": ("KEY1", "SECRET1"), "2": ("KEY2", "SECRET2"), "kim": ("KEY3", "SECRET3"), "default": ("KEY4", "SECRET4")})
        self.assertEqual(notices, [])

    # 잘못된 파일은 그 계좌만 제외하고, 다른 계좌는 그대로 사용한다
    def test_load_wrong_keys(self):
        good = {"1_appkey.txt": "KEY1", "1_appsecret.txt": "SECRET1"}
        for files, word in (
            ({"2_appkey.txt": "KEY2"}, "appsecret 파일이 없습니다"),
            ({"2_appkey.txt": "KEY2", "2_appsecret.txt": " \n"}, "비어 있거나"),
            ({"2_appkey.txt": "KEY2", "appkey_2.txt": "KEY3", "2_appsecret.txt": "SECRET2"}, "여러 개"),
            ({"2_appkey.txt": "KEY1", "2_appsecret.txt": "SECRET1"}, "같은 App Key"),
            ({"두번째.txt": "KEY2"}, "사용하지 않습니다"),
        ):
            keys, notices = self.loadKeys({**good, **files})
            self.assertEqual(keys, {"1": ("KEY1", "SECRET1")})
            self.assertEqual(len(notices), 1, notices)
            self.assertIn(word, notices[0])


if __name__ == "__main__":
    unittest.main()

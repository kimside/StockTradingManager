import asyncio
import tempfile
import unittest

from web.picker import ETF_CODES, summarize
from web.tests.helper import CODE, Bench, until

# 100010, 100030은 기준에 맞고, 나머지는 기준을 하나씩만 벗어난다
STOCKS = {
    CODE: ("정상1", 10000), "100030": ("정상2", 20000), "100020": ("작은회사", 10000), "100040": ("관리종목", 10000), "100050": ("투자경고", 10000),
    "100060": ("비싼주식", 50100), "100070": ("거래적음", 10000), "100080": ("변동큼", 10000), "100090": ("급등주", 10000), "100100": ("신규상장", 10000),
    "100110": ("거래정지", 10000), "100120": ("정리매매", 10000), "100015": ("우선주", 10000), "100130": ("가상스팩1호", 10000), "900110": ("해외기업", 10000),
}
DETAILS = {
    CODE: {"amount": 6e9}, "100030": {"amount": 9e9, "range": 3.9, "surge": 29}, "100020": {"marketCap": 9.9e11}, "100040": {"auditInfo": "관리종목"},
    "100050": {"orderWarning": "3"}, "100070": {"amount": 4.9e9}, "100080": {"range": 4.2}, "100090": {"surge": 31}, "100100": {"days": 50},
    "100110": {"isHalt": True}, "100120": {"state": "증거금100%|정리매매"},
}
TWO = {CODE: ("정상1", 10000), "100030": ("정상2", 10000)}


class PickerTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, b, mode="auto:stock"):
        await b.engine.start(mode)
        await until(lambda: b.engine.watchDate == b.engine.today)

    @staticmethod
    def dailyCount(b):
        return len(b.orders("ka10081"))

    async def test_each_rule(self):
        async with Bench(stocks=STOCKS) as b:
            b.server.details = DETAILS
            await self.start(b)
            self.assertEqual([row["stockCode"] for row in b.engine.getState()["conStocks"]], ["100030", CODE])  # 거래대금이 큰 순서
            self.assertEqual([row["stockName"] for row in b.engine.getState()["conStocks"]], ["정상2", "정상1"])
            asked = {body["stk_cd"] for body in b.orders("ka10081")}
            self.assertEqual(asked, {CODE, "100030", "100070", "100080", "100090", "100100", "100110"})  # 목록만으로 뺄 수 있는 종목은 조회하지 않는다
            self.assertIn("감시할 종목 2개: 정상2, 정상1", b.engine.logs[-1]["message"])
            self.assertIn("감시 2종목", b.engine.getSummary()["status"]["message"])

    async def test_trades_only_picked_stocks(self):
        async with Bench(stocks={**TWO, "100080": ("변동큼", 10000)}, settings={"vTradeMaxCount": 5}) as b:
            b.server.details = {"100080": {"range": 10}}
            await b.run("auto:stock")
            for code in ("100080", CODE):
                await b.ticks(10000, 10, 60, code)
            await until(lambda: CODE in b.engine.twMyStocks.rows)
            self.assertEqual(list(b.server.holdings), [CODE])
            self.assertIn("자동 선정 신규 매수", [row["message"] for row in b.engine.logs if row["title"] == "신규매수"][0])
            await b.ticks(8900, 10)  # 추가매수와 매도 규칙은 조건식을 사용할 때와 같다
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 12)
            await b.ticks(9500, -10)
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] == 9)
            await b.ticks(9500, -10)
            await until(lambda: CODE not in b.server.holdings)
            self.assertEqual(b.server.violations, [])

    async def test_settings_change_picks_again(self):
        async with Bench(stocks=STOCKS) as b:
            b.server.details = DETAILS
            await self.start(b)
            count = self.dailyCount(b)
            b.engine.applySettings({"vPickRange": 5.0})
            await until(lambda: set(b.engine.conStocks) == {CODE, "100030", "100080"})
            self.assertEqual(self.dailyCount(b), count)  # 오늘 받은 일봉을 다시 사용한다
            b.engine.applySettings({"vPickAmount": 100000.0})
            await until(lambda: not b.engine.conStocks and not b.engine.watchMessage)
            self.assertIn("기준에 맞는 종목이 없습니다", b.engine.logs[-1]["message"])
            b.engine.applySettings({"vTradeMaxCount": 3})
            self.assertTrue(b.engine.watchTask.done())

    async def test_settings_change_while_picking(self):
        async with Bench(stocks=STOCKS, clientOptions={"interval": 0.15}) as b:
            b.server.details = DETAILS
            await b.engine.start("auto:stock")
            await until(lambda: self.dailyCount(b) == 2)
            b.engine.applySettings({"vPickMaxPrice": 60000, "vPickMarketCap": 0.5})
            await until(lambda: b.engine.watchDate == b.engine.today)
            self.assertEqual(set(b.engine.conStocks), {CODE, "100030", "100020", "100060"})

    async def test_restart_uses_saved_daily(self):
        with tempfile.TemporaryDirectory() as dataDir:
            async with Bench(dataDir, stocks=TWO) as b:
                await self.start(b)
                self.assertEqual(self.dailyCount(b), 2)
                await b.engine.close()
                engine = await b.startEngine()
                self.assertEqual(engine.autoMode, "auto:stock")  # 고른 방식은 기억하지만 저절로 시작하지는 않는다
                self.assertFalse(engine.myStrategy.isRun)
                await self.start(b)
                self.assertEqual((self.dailyCount(b), set(engine.conStocks)), (2, set(TWO)))

    async def test_failure_is_retried(self):
        async with Bench(stocks=STOCKS, engineTimes={"RETRY_SEC": 0.5}) as b:
            b.server.details = DETAILS
            original, count = b.server._ka10081, 0

            def reply(body):
                nonlocal count
                count += 1
                if count > 2:
                    raise ValueError("서버 점검중입니다")
                return original(body)

            b.server._ka10081 = reply
            await b.engine.start("auto:stock")
            await until(lambda: "다시 시도" in b.engine.watchMessage)
            self.assertEqual(b.engine.conStocks, {})
            b.server._ka10081 = original
            await until(lambda: b.engine.watchDate == b.engine.today)
            self.assertEqual(set(b.engine.conStocks), {CODE, "100030"})
            asked = [body["stk_cd"] for body in b.orders("ka10081")]
            self.assertEqual([asked.count(code) for code in asked[:2]], [1, 1])  # 이미 받은 종목은 다시 조회하지 않는다

    # 종목을 고르지 못해도 보유종목은 계속 매매한다
    async def test_held_stock_is_sold_while_picking_fails(self):
        async with Bench(stocks=TWO, engineTimes={"RETRY_SEC": 0.2}) as b:
            await b.run("auto:stock")
            await b.ticks(10000, 10, 60)
            await until(lambda: CODE in b.engine.twMyStocks.rows)
            await b.engine.stop()

            def fail(body):
                raise ValueError("서버 점검중입니다")

            b.server._ka10099 = fail
            await b.engine.start("auto:stock")
            await b.ticks(10500, -10)
            await until(lambda: b.engine.twMyStocks.rows[CODE]["stockCount"] < 4)
            await b.ticks(10500, -10)
            await until(lambda: CODE not in b.server.holdings)
            self.assertEqual(b.engine.conStocks, {})

    async def test_etf(self):
        etfs = {ETF_CODES[0]: ("예시 코스피200", 60000), ETF_CODES[2]: ("예시 코스닥150", 15000), CODE: ("정상1", 10000)}
        async with Bench(stocks=etfs) as b:
            await self.start(b, "auto:etf")
            self.assertEqual({row["stockCode"] for row in b.engine.getState()["conStocks"]}, {ETF_CODES[0], ETF_CODES[2]})
            self.assertEqual(self.dailyCount(b), 0)
            self.assertIn("예시 코스피200은(는) 1주가 60,000원이라", b.engine.logs[-1]["message"])
            self.assertNotIn("예시 코스닥150은(는)", b.engine.logs[-1]["message"])

    async def test_stop_while_picking(self):
        async with Bench(stocks=STOCKS, clientOptions={"interval": 0.2}) as b:
            b.server.details = DETAILS
            await b.engine.start("auto:stock")
            await until(lambda: "/" in b.engine.getSummary()["status"]["message"])
            await b.engine.stop()
            count = self.dailyCount(b)
            await asyncio.sleep(1)
            self.assertLessEqual(self.dailyCount(b), count + 1)
            self.assertEqual((b.engine.conStocks, b.engine.watchDate, b.engine.watchMessage), ({}, "", ""))
            await self.start(b)
            self.assertEqual(set(b.engine.conStocks), {CODE, "100030"})

    # 장 시작 전에 골랐다면, 당일 지정된 관리종목 등이 반영된 뒤에 다시 고른다
    async def test_early_pick_is_renewed(self):
        async with Bench(stocks=TWO, settings={"vRunStartTime": "0900"}) as b:
            b.engine._clock = lambda: "0700"
            await self.start(b)
            await asyncio.sleep(0.6)
            self.assertEqual(set(b.engine.conStocks), set(TWO))
            b.server.details = {"100030": {"auditInfo": "투자경고"}}
            b.engine._clock = lambda: "0830"
            await until(lambda: set(b.engine.conStocks) == {CODE})
            self.assertEqual(self.dailyCount(b), 2)

    async def test_new_day_picks_again(self):
        async with Bench(stocks=TWO, settings={"vRunStartTime": "0900"}) as b:
            await b.run("auto:stock")
            await b.ticks(10000, 10, 40)
            b.engine._clock = lambda: "0000"
            b.engine.picker.date = "20000101"
            b.engine.today = "2000-01-01"
            await until(lambda: b.engine.today != "2000-01-01")
            await asyncio.sleep(0.6)
            self.assertEqual((b.engine.conStocks, b.engine.myStrategy.conStrategy), ({}, {}))
            self.assertIn("08:30", b.engine.getSummary()["status"]["message"])
            b.engine._clock = lambda: "0830"
            await until(lambda: set(b.engine.conStocks) == set(TWO))
            self.assertEqual(self.dailyCount(b), 4)  # 날짜가 바뀌면 일봉도 새로 받는다

    async def test_reconnect_keeps_picked_stocks(self):
        async with Bench(stocks=TWO) as b:
            await b.run("auto:stock")
            await b.server.dropSockets()
            await until(lambda: not b.engine.ready)
            await until(lambda: b.engine.ready)
            await until(lambda: any({("0B", code) for code in TWO} <= items for items in b.server.sockets.values()))
            self.assertEqual(set(b.engine.conStocks), set(TWO))


class SummaryTest(unittest.TestCase):
    @staticmethod
    def bar(day, close, high, low, volume):
        return {"dt": "2026{0:04d}".format(day), "cur_prc": str(close), "high_pric": str(high), "low_pric": str(low), "trde_qty": str(volume)}

    def test_summary(self):
        rows = [self.bar(100 + day, 100, 102, 98, 10) for day in range(41)] + [self.bar(200 + day, 120, 126, 114, 20) for day in range(20)]
        today = self.bar(300, 900, 990, 100, 999)
        self.assertEqual([round(value, 6) for value in summarize([today, *rows], "20260300")], [2400, 10, 20])
        self.assertIsNone(summarize(rows[1:], "20260300"))  # 60일 전 가격이 없는 종목
        self.assertIsNone(summarize([], "20260300"))
        self.assertIsNone(summarize([*rows, self.bar(250, 120, 0, 0, 0)], "20260300"))  # 어제 거래정지


if __name__ == "__main__":
    unittest.main()

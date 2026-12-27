import asyncio
import contextlib
import io
import json
import os
import re
import socket
import tempfile
import unittest
from unittest import mock

import aiohttp
from aiohttp import web

from web import app
from web.accounts import MOCK_DIR, REAL_DIR, AccountManager
from web.app import WebApp
from web.fake_kiwoom import FakeKiwoom
from web.kiwoom_rest import KiwoomClient
from web.tests.helper import ALWAYS, CODE, until

OTHER = "100020"
TWO = {CODE: ("가상전자", 10000), OTHER: ("가상바이오", 10000)}


class Office:
    """계좌별 가상 서버와 키 폴더, 웹서버를 함께 실행한다. App Key의 이름으로 접속할 가상 서버를 정한다"""

    def __init__(self, isReal=False, **servers):
        self.isReal = isReal
        self.folder = REAL_DIR if isReal else MOCK_DIR
        self.servers = {name: FakeKiwoom(TWO, appKey=name, accountNo=no) for name, no in servers.items()}

    async def __aenter__(self):
        self.temp = tempfile.TemporaryDirectory()
        self.keyDir, self.dataDir = os.path.join(self.temp.name, "keys"), os.path.join(self.temp.name, "data")
        for name in (MOCK_DIR, REAL_DIR):
            os.makedirs(os.path.join(self.keyDir, name))
        for server in self.servers.values():
            await server.open()
        await self.startManager()
        return self

    async def startManager(self):
        self.manager = AccountManager(self.keyDir, self.dataDir, self.createClient, self.isReal)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.runner = web.AppRunner(WebApp(self.manager, port, False).app, access_log=None, shutdown_timeout=0.2)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", port).start()
        self.session = aiohttp.ClientSession("http://127.0.0.1:{0}".format(port))

    async def stopManager(self):
        await self.session.close()
        await self.runner.cleanup()
        await self.manager.close()

    async def __aexit__(self, *_):
        await self.stopManager()
        for server in self.servers.values():
            await server.close()
        self.temp.cleanup()

    def createClient(self, key):
        server = self.servers[key[0]]
        return KiwoomClient(key, server.restUrl, server.socketUrl, interval=0, timeout=2, isReal=self.isReal)

    def putKey(self, accountId, key, folder=None):
        folder = self.folder if folder is None else folder
        for kind, text in (("appkey", key), ("appsecret", "secret")):
            with open(os.path.join(self.keyDir, folder, "{0}_{1}.txt".format(accountId, kind)), "w", encoding="utf-8") as fileData:
                fileData.write(text)

    def deleteKey(self, accountId, folder=MOCK_DIR):
        for kind in ("appkey", "appsecret"):
            os.remove(os.path.join(self.keyDir, folder, "{0}_{1}.txt".format(accountId, kind)))

    # 키 파일을 넣고 매매할 수 있는 상태까지 기다린다
    async def connect(self, **keys):
        for accountId, key in keys.items():
            self.putKey(accountId, key)
        await self.manager.scan()
        for accountId in keys:
            engine = self.manager.engines[accountId]
            await until(lambda: engine.ready and engine.conditions, message=accountId)

    async def post(self, name, **body):
        async with self.session.post("/api/" + name, json=body) as response:
            return (await response.json()).get("error")

    # 계좌에 연결된 가상 서버에서 시세를 보낸다(전략은 체결이 50건 넘게 쌓여야 매수한다)
    async def ticks(self, accountId, price, code=CODE):
        engine = self.manager.engines[accountId]
        server = self.servers[self.manager.keys[accountId][0]]
        await until(lambda: code in engine.stockNames and any(("0B", code) in items for items in server.sockets.values()))
        for _ in range(60):
            server.trade(code, price, 10)
        await asyncio.sleep(0.1)


class AccountTest(unittest.IsolatedAsyncioTestCase):
    async def test_accounts_trade_separately(self):
        async with Office(a="8100000111", b="8100000211", c="8100000311") as o:
            await o.connect(a="a", b="b", c="c")
            engines = o.manager.engines
            self.assertEqual(list(engines), ["a", "b", "c"])
            for accountId, amount in (("a", 50000), ("b", 90000), ("c", 50000)):
                self.assertIsNone(await o.post("settings", account=accountId, accountName="계좌" + accountId, vBuyAmountValue=amount, **ALWAYS))
            for accountId in ("a", "b"):
                self.assertIsNone(await o.post("start", account=accountId, seq="0"))
            self.assertEqual([engine.myStrategy.isRun for engine in engines.values()], [True, True, False])

            # 각자 자기 계좌에서 설정한 금액만큼 산다
            await asyncio.gather(o.ticks("a", 10000), o.ticks("b", 10000, OTHER))
            await until(lambda: CODE in engines["a"].twMyStocks.rows and OTHER in engines["b"].twMyStocks.rows)
            self.assertEqual([{code: row[0] for code, row in server.holdings.items()} for server in o.servers.values()], [{CODE: 4}, {OTHER: 8}, {}])
            self.assertFalse(o.servers["c"].orders)
            self.assertFalse(engines["c"].twMyStocks.rows or engines["c"].appSettings.orderList)

            # a의 연결이 끊어지고 서버가 응답하지 않아도 b는 계속 매매한다
            o.servers["a"].badPaths = {"/api/websocket", "/api/dostk/websocket"}
            await o.servers["a"].dropSockets()
            await until(lambda: not engines["a"].ready)
            self.assertTrue(engines["b"].ready)
            await o.ticks("b", 8900, OTHER)  # 추가매수(보유수량의 2배)
            await until(lambda: engines["b"].twMyStocks.rows[OTHER]["stockCount"] == 24)
            self.assertEqual(o.servers["a"].holdings[CODE][0], 4)

            self.assertIsNone(await o.post("stop", account="b"))
            self.assertEqual([engine.myStrategy.isRun for engine in engines.values()], [True, False, False])
            self.assertIsNone(await o.post("start", account="c", seq="1"))
            self.assertIsNone(await o.post("stopAll"))
            self.assertFalse(any(engine.myStrategy.isRun for engine in engines.values()))
            self.assertFalse(sum((server.violations for server in o.servers.values()), []))

    async def test_stock_of_other_account_is_not_bought(self):
        async with Office(a="8100000111", b="8100000211") as o:
            await o.connect(a="a", b="b")
            a, b = o.manager.engines["a"], o.manager.engines["b"]
            for accountId in ("a", "b"):
                self.assertIsNone(await o.post("settings", account=accountId, vTradeMaxCount=2, **ALWAYS))
                self.assertIsNone(await o.post("start", account=accountId, seq="0"))
            # 두 계좌에 같은 신호가 동시에 나와도 한 계좌만 산다
            await asyncio.gather(o.ticks("a", 10000), o.ticks("b", 10000))
            await until(lambda: len(a.twMyStocks.rows) + len(b.twMyStocks.rows) == 1)
            await asyncio.gather(o.ticks("a", 10000), o.ticks("b", 10000))
            owner, other = ("a", "b") if a.twMyStocks.rows else ("b", "a")
            self.assertFalse(o.servers[other].requests and any(apiId == "kt10000" for apiId, _ in o.servers[other].requests))
            self.assertFalse(o.manager.engines[other].appSettings.orderList)

            # 다른 종목은 사고, 보유한 계좌의 추가매수는 막지 않는다
            await o.ticks(other, 10000, OTHER)
            await until(lambda: OTHER in o.manager.engines[other].twMyStocks.rows)
            await o.ticks(owner, 8900)
            await until(lambda: o.manager.engines[owner].twMyStocks.rows[CODE]["stockCount"] == 12)
            # 보유하던 계좌가 모두 팔면 살 수 있다
            o.servers[owner].userOrder(2, CODE, 12, 8900)
            await until(lambda: CODE not in o.manager.engines[owner].twMyStocks.rows)
            await o.ticks(other, 8900)
            await until(lambda: CODE in o.manager.engines[other].twMyStocks.rows)

    # 실전투자로 실행하면 실전투자 폴더의 키만 사용하고, 확인하지 않으면 시작하지 않는다
    async def test_real_mode(self):
        async with Office(isReal=True, a="8100000111", mock="8100000911") as o:
            o.putKey("lee", "mock", MOCK_DIR)
            await o.connect(kim="a")
            engine = o.manager.engines["kim"]
            self.assertEqual((list(o.manager.engines), o.manager.otherAccounts, o.servers["mock"].tokenCount), (["kim"], ["lee"], 0))
            self.assertEqual((engine.buyTaxRate, engine.sellTaxRate, engine.taxRate), (0.00015, 0.00015, 0.002))
            self.assertIn("실전투자 서버에 연결", engine.statusMessage)
            async with o.session.ws_connect("/ws") as ws:
                state = json.loads((await ws.receive()).data)
            self.assertEqual((state["isReal"], os.path.basename(state["useDir"]), os.path.basename(state["otherDir"])), (True, REAL_DIR, MOCK_DIR))

            self.assertIsNone(await o.post("settings", account="kim", **ALWAYS))
            for body in ({}, {"isConfirmed": False}, {"isConfirmed": "true"}, {"isConfirmed": 1}):
                self.assertIn("확인한 뒤에", await o.post("start", account="kim", seq="0", **body))
            self.assertFalse(engine.myStrategy.isRun or any(apiId.startswith("kt100") for apiId, _ in o.servers["a"].requests))
            self.assertIsNone(await o.post("start", account="kim", seq="0", isConfirmed=True))
            await o.ticks("kim", 10000)
            await until(lambda: CODE in engine.twMyStocks.rows)

            o.servers["a"].isWrongKind, engine.client.token = True, None
            await o.servers["a"].dropSockets()
            await until(lambda: "8030" in engine.statusMessage)
            self.assertIn("모의투자 키이면 모의투자 폴더로", engine.statusMessage)

    async def test_request_needs_account(self):
        async with Office(a="8100000111", b="8100000211") as o:
            await o.connect(a="a", b="b")
            for body in ({}, {"account": "없는계좌"}, {"account": ["a"]}, {"account": None}):
                for name in ("start", "stop", "settings", "unban", "conditions"):
                    self.assertIn("계좌를 찾을 수 없습니다", await o.post(name, seq="0", **body))
            self.assertFalse(any(engine.myStrategy.isRun for engine in o.manager.engines.values()))

    async def test_name_and_settings(self):
        async with Office(a="8100000111", b="8100000211") as o:
            await o.connect(**{"8100123411": "a", "8100-5678": "b"})
            first, second = o.manager.engines["8100123411"], o.manager.engines["8100-5678"]
            self.assertEqual((first.name, second.name), ("계좌 1234", "계좌 5678"))
            self.assertIsNone(await o.post("settings", account=first.accountId, accountName=" 내 계좌 ", vTradeMaxCount=3))
            self.assertEqual((first.name, first.appSettings.vTradeMaxCount, second.appSettings.vTradeMaxCount), ("내 계좌", 3, 1))
            # 이름과 설정값 중 하나라도 잘못되면 둘 다 바꾸지 않는다
            self.assertIn("다른 계좌", await o.post("settings", account=second.accountId, accountName="내 계좌", vTradeMaxCount=5))
            self.assertIn("vTradeMaxCount", await o.post("settings", account=second.accountId, accountName="새이름", vTradeMaxCount=0))
            self.assertIn("20자", await o.post("settings", account=second.accountId, accountName="가" * 21))
            self.assertEqual((second.customName, second.appSettings.vTradeMaxCount), ("", 1))

            # 다시 실행해도 계좌별로 유지되고, 자동매매는 저절로 시작되지 않는다
            await o.stopManager()
            await o.startManager()
            await o.manager.scan()
            engines = o.manager.engines
            self.assertEqual([(engine.name, engine.appSettings.vTradeMaxCount, engine.myStrategy.isRun)
                              for engine in (engines[first.accountId], engines[second.accountId])], [("내 계좌", 3, False), ("계좌 5678", 1, False)])

    # 다른 이름의 키 파일이라도 계좌번호가 같으면 접속하지 않는다
    async def test_same_account_is_not_opened_twice(self):
        async with Office(a="8100000111", a2="8100000111", b="8100000211") as o:
            await o.connect(a="a", c="b")
            o.putKey("z", "a2")
            await o.manager.scan()
            engine = o.manager.engines["z"]
            await until(lambda: "이미 거래하는 계좌" in engine.statusMessage)
            self.assertFalse(engine.ready or o.servers["a2"].sockets)
            self.assertIsNotNone(await o.post("start", account="z", seq="0"))
            self.assertTrue(o.manager.engines["a"].ready)

            # 먼저 연결한 쪽의 키를 빼면 거래할 수 있다
            o.deleteKey("a")
            await o.manager.scan()
            self.assertEqual(list(o.manager.engines), ["c", "z"])
            await until(lambda: engine.ready)

    async def test_change_keys_while_running(self):
        async with Office(a="8100000111", b="8100000211", c="8100000311") as o:
            await o.connect(x="a", y="b")
            x, y = o.manager.engines["x"], o.manager.engines["y"]
            for accountId in ("x", "y"):
                self.assertIsNone(await o.post("settings", account=accountId, **ALWAYS))
                self.assertIsNone(await o.post("start", account=accountId, seq="0"))
            await o.ticks("x", 10000)
            await until(lambda: CODE in x.twMyStocks.rows)
            await o.ticks("x", 8900)
            await until(lambda: x.twMyStocks.rows[CODE]["stockCount"] == 12)

            # 매매중에는 키를 바꾸거나 지워도 그대로 거래한다
            o.putKey("x", "c")
            await o.manager.scan()
            self.assertIs(o.manager.engines["x"], x)
            self.assertIn("바뀌었습니다", o.manager.notices[0])
            self.assertTrue(x.myStrategy.isRun and x.ready)

            # 정지하면 새 키로 연결하고, 이전 계좌의 매매상태는 사용하지 않는다. 다른 계좌는 영향이 없다
            self.assertTrue(x.appSettings.orderList and x.appSettings.myStrategy)
            self.assertIsNone(await o.post("stop", account="x"))
            await o.connect(x="c")
            new = o.manager.engines["x"]
            self.assertIsNot(new, x)
            self.assertFalse(new.appSettings.orderList or new.appSettings.myStrategy or new.orderTags or new.twMyStocks.rows)
            self.assertEqual((new.appSettings.vRunStartTime, new.accountNo, o.manager.notices), ("0000", "8100000311", []))
            self.assertIs(o.manager.engines["y"], y)
            self.assertTrue(y.myStrategy.isRun and y.ready)
            self.assertNotIn("8100000111", o.manager.owners)

    # 실전투자 폴더의 키는 보관만 하고 서버로 보내지 않는다. 같은 이름의 모의투자 계좌와도 섞이지 않는다
    async def test_real_keys_are_only_stored(self):
        async with Office(a="8100000111", real="8100000911") as o:
            o.putKey("kim", "real", REAL_DIR)
            o.putKey("lee", "real2", REAL_DIR)
            await o.connect(kim="a")
            self.assertEqual((o.manager.otherAccounts, o.manager.notices), (["kim", "lee"], []))
            self.assertEqual((list(o.manager.engines), o.manager.keys["kim"][0]), (["kim"], "a"))
            self.assertEqual((o.servers["a"].tokenCount, o.servers["real"].tokenCount), (1, 0))
            async with o.session.ws_connect("/ws") as ws:
                state = json.loads((await ws.receive()).data)
            self.assertEqual((state["isReal"], state["otherAccounts"], os.path.basename(state["useDir"]), os.path.basename(state["otherDir"])),
                             (False, ["kim", "lee"], MOCK_DIR, REAL_DIR))
            self.assertNotIn("real2", json.dumps(state))

            # 짝이 맞지 않는 실전투자 키와, 두 폴더에 모두 넣은 키를 안내한다. 모의투자 거래에는 영향이 없다
            os.remove(os.path.join(o.keyDir, REAL_DIR, "lee_appsecret.txt"))
            o.putKey("kim", "a", REAL_DIR)
            engine = o.manager.engines["kim"]
            await o.manager.scan()
            self.assertEqual(o.manager.otherAccounts, ["kim"])
            self.assertIn("실전투자 폴더 - lee: appsecret 파일이 없습니다", o.manager.notices[0])
            self.assertIn("kim: 같은 App Key가", o.manager.notices[1])
            self.assertTrue(o.manager.engines["kim"] is engine and engine.ready)

    async def test_key_outside_folders_is_not_used(self):
        async with Office(a="8100000111") as o:
            for name in (MOCK_DIR, REAL_DIR):
                os.rmdir(os.path.join(o.keyDir, name))
            o.putKey("kim", "a", "")
            await o.manager.scan()  # 폴더가 없으면 만든다
            self.assertEqual((o.manager.engines, len(o.manager.notices), o.servers["a"].tokenCount), ({}, 1, 0))
            self.assertIn("kim_appkey.txt, kim_appsecret.txt: 모의투자 또는 실전투자 폴더로", o.manager.notices[0])
            for kind in ("appkey", "appsecret"):
                name = "kim_{0}.txt".format(kind)
                os.replace(os.path.join(o.keyDir, name), os.path.join(o.keyDir, MOCK_DIR, name))
            await o.manager.scan()
            await until(lambda: o.manager.engines["kim"].ready)
            self.assertEqual(o.manager.notices, [])

    async def test_real_key_in_mock_folder(self):
        async with Office(a="8100000111") as o:
            o.servers["a"].isWrongKind = True
            o.putKey("kim", "a")
            await o.manager.scan()
            await until(lambda: "8030" in o.manager.engines["kim"].statusMessage)
            self.assertIn("실전투자 폴더로 옮기고", o.manager.engines["kim"].statusMessage)

    async def test_wrong_account_does_not_block_others(self):
        async with Office(a="8100000111", b="8100000211") as o:
            o.servers["b"].appKey = "다른키"
            o.putKey("b", "b")
            os.makedirs(os.path.join(o.dataDir, "c"))
            with open(os.path.join(o.dataDir, "c", "state.json"), "w", encoding="utf-8") as fileData:
                fileData.write("[]")  # 읽을 수 없는 저장파일
            o.putKey("c", "c")
            with contextlib.redirect_stderr(io.StringIO()) as output:
                await o.connect(a="a")
                await o.manager.scan()
            self.assertEqual(output.getvalue().count("Traceback"), 1)
            self.assertEqual((list(o.manager.engines), len(o.manager.notices)), (["a", "b"], 1))
            self.assertIn("c: 계좌를 열지 못했습니다", o.manager.notices[0])
            await until(lambda: "8001" in o.manager.engines["b"].statusMessage)
            self.assertTrue(o.manager.engines["a"].ready)

    # 계좌번호 조회만 실패하면 파일 이름으로 구분하여 연결한다
    async def test_account_number_not_available(self):
        async with Office(a="") as o:
            await o.connect(a="a")
            self.assertEqual((o.manager.engines["a"].accountNo, o.manager.engines["a"].savedNo), ("a", ""))

    async def test_screen_shows_selected_account(self):
        async with Office(a="8100000111", b="8100000211") as o:
            async with o.session.ws_connect("/ws") as ws:
                state = json.loads((await ws.receive()).data)
                self.assertEqual((state["accounts"], state["detail"]), ([], None))
                await o.connect(a="a", b="b")

                async def detail(accountId):
                    await ws.send_str(accountId)
                    while True:
                        state = json.loads((await ws.receive(timeout=3)).data)
                        if state["accounts"] and state["detail"]["id"] == accountId:
                            return state

                for accountId in ("b", "a", "b"):
                    state = await detail(accountId)
                    self.assertEqual([row["id"] for row in state["accounts"]], ["a", "b"])
                self.assertNotIn("secret", json.dumps(state))


class RunTest(unittest.TestCase):
    # 실행 방법에 따라 서버, 저장 위치, 주소가 모두 나뉜다
    def test_run_options(self):
        def run(*options):
            seen = []

            def manager(keyDir, dataDir, isReal):
                seen.extend([os.path.relpath(dataDir, app.DATA_DIR), isReal])
                raise OSError

            with mock.patch.object(app, "AccountManager", manager), mock.patch("sys.argv", ["app", *options]), \
                    contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    app.main()
            return seen + [re.search(r"127.0.0.1:(\d+)", str(error.exception)).group(1) if seen else error.exception.code]

        self.assertEqual(run(), [".", False, "8765"])
        self.assertEqual(run("--real"), [REAL_DIR, True, "8766"])
        self.assertEqual(run("--real", "--port", "9000"), [REAL_DIR, True, "9000"])
        self.assertEqual(run("--real", "--demo"), [2])


if __name__ == "__main__":
    unittest.main()

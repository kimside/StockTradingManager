"""자동매매 웹버전. --real을 붙이지 않으면 모의투자 서버에만 연결한다

실행: python -m web.app [--real | --demo] [--port 8765] [--no-browser]
이 PC(127.0.0.1)에서만 접속할 수 있고, App Key는 서버에만 두고 브라우저로 보내지 않는다.
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
import webbrowser

from aiohttp import WSMsgType, web

from web.accounts import REAL_DIR, AccountManager
from web.fake_kiwoom import DEMO_STOCKS, FakeKiwoom
from web.kiwoom_rest import KiwoomClient, KiwoomError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_DIR = os.path.join(BASE_DIR, "keys")
DATA_DIR = os.path.join(BASE_DIR, "data")
STATIC_DIR = os.path.join(BASE_DIR, "static")
PORT = web.AppKey("port", int)


# 다른 웹사이트가 브라우저를 통해 이 서버로 요청을 보내지 못하게 한다
@web.middleware
async def localOnly(request, handler):
    hosts = ["127.0.0.1:{0}".format(request.app[PORT]), "localhost:{0}".format(request.app[PORT])]
    origin = request.headers.get("Origin")
    if request.host not in hosts or (origin is not None and origin not in ["http://" + host for host in hosts]):
        raise web.HTTPForbidden(text="이 PC에서만 접속할 수 있습니다.")
    if request.method == "POST" and request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="JSON 요청만 사용할 수 있습니다.")

    response = await handler(request)
    if not response.prepared:
        response.headers.update({
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache",
        })
    return response


class WebApp:
    def __init__(self, manager, port, isDemo):
        self.manager = manager
        self.isDemo = isDemo
        self.app = web.Application(middlewares=[localOnly])
        self.app[PORT] = port
        self.app.router.add_get("/", self._index)
        self.app.router.add_get("/ws", self._socket)
        self.app.router.add_static("/static", STATIC_DIR)
        for name in ("start", "stop", "settings", "unban", "conditions"):
            self.app.router.add_post("/api/" + name, self._action(self._forAccount(getattr(self, "_" + name))))
        self.app.router.add_post("/api/stopAll", self._action(lambda body: self.manager.stopAll()))

    async def _index(self, request):
        return web.FileResponse(os.path.join(STATIC_DIR, "index.html"))

    # 모든 계좌의 요약과 선택한 계좌의 상세내용
    def _state(self, accountId):
        engines = self.manager.engines
        engine = engines.get(accountId) or next(iter(engines.values()), None)
        return {
            "isDemo": self.isDemo, "isReal": self.manager.isReal, "notices": self.manager.notices,
            "useDir": self.manager.useDir, "otherDir": self.manager.otherDir, "otherAccounts": self.manager.otherAccounts,
            "accounts": [row.getSummary() for row in engines.values()], "detail": engine.getState() if engine is not None else None,
        }

    # 상태가 바뀐 경우에만 0.5초 간격으로 화면에 보낸다. 화면에서는 보려는 계좌ID를 보낸다
    async def _socket(self, request):
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1024)
        await ws.prepare(request)
        selected, isSelected = "", asyncio.Event()

        async def push():
            sent = None
            while True:
                isSelected.clear()
                text = json.dumps(self._state(selected), ensure_ascii=False)
                if text != sent:
                    await ws.send_str(text)
                    sent = text
                try:
                    await asyncio.wait_for(isSelected.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass

        task = asyncio.create_task(push())
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    selected = msg.data
                    isSelected.set()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return ws

    # 처리할 수 없는 요청은 사용자에게 보여줄 문구와 함께 400으로 응답한다
    def _action(self, handler):
        async def run(request):
            try:
                body = await request.json()
                if type(body) is not dict:
                    raise ValueError("잘못된 요청입니다.")
                await handler(body)
            except (ValueError, KiwoomError) as e:
                return web.json_response({"error": str(e)}, status=400)
            return web.json_response({"ok": True})
        return run

    # 요청에 적힌 계좌에만 적용한다. 계좌가 없으면 다른 계좌로 대신하지 않고 거절한다
    def _forAccount(self, handler):
        async def run(body):
            engine = self.manager.engines.get(str(body.pop("account", "")))
            if engine is None:
                raise ValueError("계좌를 찾을 수 없습니다. 화면에서 계좌를 다시 선택해 주세요.")
            await handler(engine, body)
        return run

    async def _start(self, engine, body):
        await engine.start(body.get("seq", ""), body.get("isConfirmed"))

    async def _stop(self, engine, body):
        await engine.stop()

    async def _settings(self, engine, body):
        name = str(body.pop("accountName", engine.customName))
        engine.appSettings.validate(body)  # 설정값이 잘못되었으면 이름도 바꾸지 않는다
        self.manager.rename(engine, name)
        engine.applySettings(body)

    # 재매수금지 해제(stockCode가 없으면 전체)
    async def _unban(self, engine, body):
        code = body.get("stockCode")
        for row in list(engine.appSettings.orderList):
            if code is None or row[0] == code:
                engine.unban(row[0])
        engine.save()

    async def _conditions(self, engine, body):
        await engine.refreshConditions()


# 데모는 매번 새로운 가상 계좌 3개로 시작한다
async def openDemo(manager, fakes):
    for idx, stocks in enumerate(DEMO_STOCKS, 1):
        fake = await FakeKiwoom(stocks, accountNo="810000{0:02d}11".format(idx), isAuto=True, tickSec=0.03, bias=0.77, flip=0.012).open()
        fakes.append(fake)
        manager.createClient = lambda key: KiwoomClient(key, fake.restUrl, fake.socketUrl, interval=0.05)
        engine = await manager.add("demo{0}".format(idx), ("demo", "demo"))
        engine.rename("데모 {0}".format(idx))
        engine.applySettings({"vRunStartTime": "0000", "vRunEndTime": "2359", "vTradeMaxCount": 3})


async def run(args):
    temp, fakes = tempfile.TemporaryDirectory(prefix="stock_demo_") if args.demo else None, []
    # 같은 이름의 계좌라도 설정과 매매상태가 섞이지 않도록 실전투자는 따로 저장한다
    dataDir = temp.name if temp else os.path.join(DATA_DIR, REAL_DIR) if args.real else DATA_DIR
    manager = AccountManager(KEY_DIR, dataDir, isReal=args.real)

    webApp = WebApp(manager, args.port, args.demo)
    runner = web.AppRunner(webApp.app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    scanTask = None
    try:
        await web.TCPSite(runner, "127.0.0.1", args.port).start()
        if args.demo:
            await openDemo(manager, fakes)
        else:
            scanTask = asyncio.create_task(manager.run())

        url = "http://127.0.0.1:{0}".format(args.port)
        print("{0} 실행중: {1}".format("데모(가짜 시세)" if args.demo else "[실전투자] 실제 돈으로 거래하는 자동매매" if args.real else "모의투자 자동매매", url))
        print("이 창을 닫으면 모든 계좌의 자동매매도 멈춥니다. 종료: Ctrl+C", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        if scanTask is not None:
            scanTask.cancel()
            await asyncio.gather(scanTask, return_exceptions=True)
        await manager.close()
        for fake in fakes:
            await fake.close()
        if temp is not None:
            temp.cleanup()


def main():
    parser = argparse.ArgumentParser(description="자동매매 웹버전(기본: 모의투자)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--real", action="store_true", help="실전투자 서버에 연결하여 실제 돈으로 거래")
    mode.add_argument("--demo", action="store_true", help="App Key 없이 가짜 시세로 실행")
    parser.add_argument("--port", type=int, help="기본값: 8765, 실전투자는 8766")
    parser.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
    args = parser.parse_args()
    if args.port is None:  # 열어 둔 모의투자 화면이 실전투자에 연결되지 않도록 주소를 나눈다
        args.port = 8766 if args.real else 8765
    sys.stdout.reconfigure(errors="replace")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("종료하였습니다.")
    except OSError as e:
        sys.exit("서버를 시작하지 못했습니다. 이미 실행중이면 http://127.0.0.1:{0} 을 여세요.({1})".format(args.port, e))


if __name__ == "__main__":
    main()

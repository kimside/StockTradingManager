"""모의투자 전용 자동매매 웹버전

실행: python -m web.app [--port 8765] [--demo] [--no-browser]
이 PC(127.0.0.1)에서만 접속할 수 있고, App Key는 서버에만 두고 브라우저로 보내지 않는다.
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
import webbrowser

from aiohttp import web

from web.engine import TradeEngine
from web.fake_kiwoom import FakeKiwoom
from web.kiwoom_rest import KiwoomClient, KiwoomError, loadKeys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_DIR = os.path.join(BASE_DIR, "keys")
DATA_DIR = os.path.join(BASE_DIR, "data")
STATIC_DIR = os.path.join(BASE_DIR, "static")


# 다른 웹사이트가 브라우저를 통해 이 서버로 요청을 보내지 못하게 한다
@web.middleware
async def localOnly(request, handler):
    hosts = ["127.0.0.1:{0}".format(request.app["port"]), "localhost:{0}".format(request.app["port"])]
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
    def __init__(self, engine, port, isDemo):
        self.engine = engine
        self.isDemo = isDemo
        self.app = web.Application(middlewares=[localOnly])
        self.app["port"] = port
        self.app.router.add_get("/", lambda request: self._index())
        self.app.router.add_get("/ws", self._socket)
        self.app.router.add_static("/static", STATIC_DIR)
        for name in ("start", "stop", "settings", "unban", "conditions"):
            self.app.router.add_post("/api/" + name, self._action(getattr(self, "_" + name)))

    async def _index(self):
        return web.FileResponse(os.path.join(STATIC_DIR, "index.html"))

    # 상태가 바뀐 경우에만 0.5초 간격으로 화면에 보낸다
    async def _socket(self, request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)

        async def push():
            sent = None
            while True:
                text = json.dumps({**self.engine.getState(), "isDemo": self.isDemo, "keyDir": KEY_DIR}, ensure_ascii=False)
                if text != sent:
                    await ws.send_str(text)
                    sent = text
                await asyncio.sleep(0.5)

        task = asyncio.create_task(push())
        try:
            async for _ in ws:
                pass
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

    async def _start(self, body):
        await self.engine.start(body.get("seq", ""))

    async def _stop(self, body):
        await self.engine.stop()

    async def _settings(self, body):
        self.engine.applySettings(body)

    # 재매수금지 해제(stockCode가 없으면 전체)
    async def _unban(self, body):
        code = body.get("stockCode")
        for row in list(self.engine.appSettings.orderList):
            if code is None or row[0] == code:
                self.engine.unban(row[0])
        self.engine.save()

    async def _conditions(self, body):
        if self.engine.client is None:
            raise ValueError("App Key를 먼저 넣어 주세요.")
        await self.engine.refreshConditions()


# App Key 파일을 넣으면 프로그램을 다시 실행하지 않아도 연결한다
async def connect(engine):
    while True:
        try:
            keys = loadKeys(KEY_DIR)
            if keys is not None:
                await engine.open(KiwoomClient(keys))
                return
            engine.statusMessage = "App Key를 기다리고 있습니다."
        except (ValueError, OSError) as e:
            engine.statusMessage = str(e)
        await asyncio.sleep(2)


async def run(args):
    fake = temp = None
    if args.demo:  # 데모는 매번 새로운 가상 계좌로 시작한다
        temp = tempfile.TemporaryDirectory(prefix="stock_demo_")
        fake = await FakeKiwoom(isAuto=True, tickSec=0.03, bias=0.77, flip=0.012).open()
    engine = TradeEngine(temp.name if temp else DATA_DIR)

    webApp = WebApp(engine, args.port, args.demo)
    runner = web.AppRunner(webApp.app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", args.port).start()
        if args.demo:
            engine.applySettings({"vRunStartTime": "0000", "vRunEndTime": "2359", "vTradeMaxCount": 3})
            await engine.open(KiwoomClient(("demo", "demo"), fake.restUrl, fake.socketUrl, interval=0.05))
        else:
            engine.spawn(connect(engine))

        url = "http://127.0.0.1:{0}".format(args.port)
        print("{0} 실행중: {1}".format("데모(가짜 시세)" if args.demo else "모의투자 자동매매", url))
        print("이 창을 닫으면 자동매매도 멈춥니다. 종료: Ctrl+C", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await engine.close()
        if fake is not None:
            await fake.close()
            temp.cleanup()


def main():
    parser = argparse.ArgumentParser(description="모의투자 전용 자동매매 웹버전")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--demo", action="store_true", help="App Key 없이 가짜 시세로 실행")
    parser.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
    args = parser.parse_args()
    sys.stdout.reconfigure(errors="replace")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("종료하였습니다.")
    except OSError as e:
        sys.exit("서버를 시작하지 못했습니다. 이미 실행중이면 http://127.0.0.1:{0} 을 여세요.({1})".format(args.port, e))


if __name__ == "__main__":
    main()

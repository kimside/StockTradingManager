"""여러 계좌 관리: 계좌마다 매매엔진을 따로 실행한다

App Key, 서버 연결, 설정, 매매상태, 처리내역을 계좌별로 나누므로 한 계좌의 오류가 다른 계좌의 매매를 멈추지 않는다.
"""
import asyncio
import os
import traceback

from web.engine import TradeEngine
from web.kiwoom_rest import KiwoomClient, loadKeys


class AccountManager:
    SCAN_SEC = 2  # 키 폴더를 확인하는 간격

    def __init__(self, keyDir, dataDir, createClient=KiwoomClient):
        self.keyDir = keyDir
        self.dataDir = dataDir
        self.createClient = createClient
        self.engines = {}  # {계좌ID: 매매엔진}
        self.keys = {}     # {계좌ID: 연결에 사용한 키}
        self.owners = {}   # {계좌번호: 그 계좌를 거래하는 엔진}
        self.notices = []  # 화면에 표시할 키 파일 안내

    # 키 파일을 넣거나 바꾸면 프로그램을 다시 실행하지 않아도 반영한다(다른 계좌의 매매가 끊기지 않는다)
    async def run(self):
        while True:
            try:
                await self.scan()
            except OSError as e:
                self.notices = ["키 폴더를 읽을 수 없습니다: {0}".format(e)]
            except Exception:
                traceback.print_exc()
            await asyncio.sleep(self.SCAN_SEC)

    async def scan(self):
        keys, notices = loadKeys(self.keyDir)
        for accountId, engine in list(self.engines.items()):
            if keys.get(accountId) == self.keys[accountId]:
                continue
            if engine.isIdle():
                await self.remove(accountId)
            else:
                notices.append("{0}: 키 파일이 {1}. 자동매매를 정지하고 미체결 주문이 없어지면 반영합니다.".format(
                    engine.name, "바뀌었습니다" if accountId in keys else "없어졌습니다"))
        for accountId, key in keys.items():
            if accountId not in self.engines:
                try:
                    await self.add(accountId, key)
                except Exception as e:
                    notices.append("{0}: 계좌를 열지 못했습니다({1}: {2}).".format(accountId, type(e).__name__, e))
                    if notices[-1] not in self.notices:  # 2초마다 다시 시도하므로 처음에만 출력한다
                        traceback.print_exc()
        self.notices = notices

    async def add(self, accountId, key):
        engine = TradeEngine(os.path.join(self.dataDir, accountId), accountId)
        engine.claimAccount = self._claim
        await engine.open(self.createClient(key))
        self.keys[accountId] = key
        self.engines = dict(sorted({**self.engines, accountId: engine}.items()))
        return engine

    async def remove(self, accountId):
        engine = self.engines.pop(accountId)
        self.keys.pop(accountId)
        await engine.close()
        self.owners = {no: owner for no, owner in self.owners.items() if owner is not engine}

    # 한 계좌를 두 엔진이 거래하지 않게 한다. 이미 거래하는 엔진이 있으면 그 이름을 반환한다
    def _claim(self, engine, accountNo):
        owner = self.owners.setdefault(accountNo, engine)
        return None if owner is engine else owner.name

    def rename(self, engine, name):
        name = name.strip()
        if len(name) > 20:
            raise ValueError("계좌 이름은 20자까지 입력할 수 있습니다.")
        if name and any(other.name == name for other in self.engines.values() if other is not engine):
            raise ValueError("다른 계좌에서 사용하는 이름입니다.")
        engine.rename(name)

    async def stopAll(self):
        await asyncio.gather(*(engine.stop() for engine in self.engines.values()))

    async def close(self):
        await asyncio.gather(*(engine.close() for engine in self.engines.values()), return_exceptions=True)

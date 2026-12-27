"""여러 계좌 관리: 계좌마다 매매엔진을 따로 실행한다

App Key, 서버 연결, 설정, 매매상태, 처리내역을 계좌별로 나누므로 한 계좌의 오류가 다른 계좌의 매매를 멈추지 않는다.
"""
import asyncio
import os
import traceback

from web.engine import TradeEngine
from web.kiwoom_rest import KiwoomClient, loadKeys

MOCK_DIR = "모의투자"
REAL_DIR = "실전투자"


class AccountManager:
    SCAN_SEC = 2  # 키 폴더를 확인하는 간격

    def __init__(self, keyDir, dataDir, createClient=None, isReal=False):
        self.keyDir = keyDir
        self.isReal = isReal
        self.useName, self.otherName = (REAL_DIR, MOCK_DIR) if isReal else (MOCK_DIR, REAL_DIR)
        self.useDir, self.otherDir = os.path.join(keyDir, self.useName), os.path.join(keyDir, self.otherName)
        self.otherAccounts = []  # 다른 폴더에 보관중인 계좌ID(이번 실행에서는 연결하지 않는다)
        self.dataDir = dataDir
        self.createClient = createClient or (lambda key: KiwoomClient(key, isReal=isReal))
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
        keys, notices = self._loadKeys()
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

    # 이번 실행에서 사용하는 폴더의 키만 반환한다. 다른 폴더의 키는 파일이 올바른지만 확인하고 어느 서버로도 보내지 않는다
    def _loadKeys(self):
        for path in (self.useDir, self.otherDir):
            os.makedirs(path, exist_ok=True)
        keys, useNotices = loadKeys(self.useDir)
        otherKeys, otherNotices = loadKeys(self.otherDir)
        self.otherAccounts = list(otherKeys)

        notices = ["{0} 폴더 - {1}".format(name, text)
                   for name, texts in ((self.useName, useNotices), (self.otherName, otherNotices)) for text in texts]
        outside = [name for name in sorted(os.listdir(self.keyDir)) if name.lower().endswith(".txt")]
        if outside:
            notices.append("{0}: {1} 또는 {2} 폴더로 옮겨 주세요. keys 폴더에 바로 넣은 키는 사용하지 않습니다.".format(", ".join(outside), MOCK_DIR, REAL_DIR))
        appKeys = {key[0] for key in keys.values()}
        for accountId in [accountId for accountId, key in otherKeys.items() if key[0] in appKeys]:
            notices.append("{0}: 같은 App Key가 {1} 폴더와 {2} 폴더에 모두 있습니다. 맞는 폴더에만 두세요.".format(accountId, MOCK_DIR, REAL_DIR))
        return keys, notices

    async def add(self, accountId, key):
        engine = TradeEngine(os.path.join(self.dataDir, accountId), accountId, self.isReal)
        engine.claimAccount = self._claim
        engine.isHeldByOther = self._isHeldByOther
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

    # 여러 계좌가 같은 종목에 함께 묶이거나, 한 계좌가 파는 주식을 다른 계좌가 사지 않게 한다
    def _isHeldByOther(self, engine, code):
        return any(code in other.myStrategy.getTradeStocks() for other in self.engines.values() if other is not engine)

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

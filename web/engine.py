"""자동매매 엔진: 기존 매매전략(InfiniteStrategy)을 키움 REST API에 연결한다

전략 코드는 PyQt 버전과 같은 파일을 그대로 사용하고, 이 엔진이 메인화면(parent) 역할을 대신한다.
보유수량은 주문번호별 누적체결량의 차이로만 바꾸므로, 같은 이벤트를 두 번 받거나 순서가 바뀌어도 결과가 같다.
"""
import asyncio
import collections
import datetime
import math
import os
import time
import traceback
from types import SimpleNamespace

import modules.strategy.InfiniteStrategy as strategyModule
from modules.strategy.InfiniteStrategy import InfiniteStrategy
from web.kiwoom_rest import INVALID_TOKEN, RATE_LIMIT, KiwoomError, UncertainError, orderNo
from web.picker import AUTO_MODES, StockPicker
from web.store import AppSettings, JsonFile, Table

# 전략이 매 틱마다 콘솔에 출력하는 안내는 사용하지 않는다(필요한 내용은 처리내역에 기록한다)
strategyModule.print = lambda *args, **kwargs: None

# 화면번호: REST API에는 화면번호가 없어, 주문번호별로 직접 보관한다
SCREEN_NAME = {
    "3001": "신규매수", "3011": "추가매수", "3012": "분할매도", "3013": "수익보존 매도", "3015": "수익 전량매도",
    "3016": "추가매수 반등 매도", "3021": "추가매수", "3022": "수익달성 매도",
}
# 주문이 취소되면 되돌려야 하는 전략 횟수
COUNT_KEY = {
    "3011": "tsAddBuy", "3021": "slAddBuy",
    "3012": "tsDivSell", "3013": "tsDivSell", "3015": "tsDivSell", "3016": "tsDivSell", "3022": "slDivSell",
}
SIDE_NAME = {1: "매수", 2: "매도", 3: "매수취소", 4: "매도취소"}
MARKET_STATE = {
    "0": "장시작전", "2": "장마감전 동시호가", "3": "장시작", "4": "장종료 예상지수종료", "8": "장마감", "9": "장종료",
    "a": "시간외 종가매매 시작", "b": "시간외 종가매매 종료", "c": "시간외 단일가 시작", "d": "시간외 단일가 종료",
}
MAX_REAL_STOCKS = 180  # 실시간 등록 한도(200종목)보다 여유있게 사용한다
AUTO_PICK_TIME = "0830"  # 관리종목 지정 등 당일 정보가 반영된 뒤에 자동 선정한다


def toInt(value):
    try:
        return int(float(str(value).replace(",", "").strip() or 0))
    except ValueError:
        return 0


def toFloat(value):
    try:
        return float(str(value).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


# A005930, 005930_AL -> 005930
def stockCode(value):
    return str(value or "").strip().split("_")[0][-6:]


# 호가단위(화면에 표시하는 예상가격 계산용)
def priceTick(price):
    for limit, tick in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if price < limit:
            return tick
    return 1000


# 화면에는 계좌번호 전체 대신 끝 4자리만 표시한다(8자리 뒤의 2자리는 계좌 종류). 번호가 아니면 파일 이름을 그대로 쓴다
def defaultName(accountId):
    digits = accountId.replace("-", "")
    return "계좌 " + digits[:8][-4:] if digits.isdigit() and len(digits) >= 8 else accountId


class TradeEngine:
    # 모의투자 수수료(매수/매도 각 0.35%)와 세금(0.2%)
    buyTaxRate = 0.0035
    sellTaxRate = 0.0035
    taxRate = 0.002
    REAL_FEE_RATE = 0.00015  # 실전투자 수수료(매수/매도 각 0.015%, 기존 프로그램과 같은 값). 세금은 같다

    SYNC_SEC = 60         # 서버 잔고와 정기적으로 맞추는 간격
    UNCERTAIN_SEC = 3     # 응답을 받지 못한 주문이 서버에 반영될 때까지 기다리는 시간
    CONFIRM_SEC = 5       # 취소 확인을 기다리는 시간
    BALANCE_SEC = 2       # 잔고 이벤트와 보유수량이 다를 때 기다리는 시간
    SETTLE_SEC = 0.3      # 잔고 조회 직후 늦게 도착하는 이벤트를 기다리는 시간
    SAVE_SEC = 10         # 매매상태를 정기적으로 저장하는 간격
    RECHECK_SEC = 3       # 매도한 기록 없이 보유종목이 줄었을 때 다시 조회하는 간격(조회할 때마다 이만큼씩 길어진다)
    RECHECK_COUNT = 3     # 그때 같은 결과가 이 횟수만큼 이어지면 받아들인다
    SOLD_SEC = 180        # 매도한 수량이 서버의 잔고에 늦게 반영될 수 있다고 보는 시간
    UNKNOWN_COUNT = 3     # 체결도 취소도 확인되지 않은 매수주문이 이 횟수만큼 이어지면 매수를 멈춘다
    RETRY_SEC = 60        # 감시할 종목을 찾지 못했을 때 다시 시도하는 간격

    def __init__(self, dataDir, accountId="default", isReal=False):
        self.dataDir = dataDir
        self.accountId = accountId
        self.isReal = isReal
        if isReal:
            self.buyTaxRate = self.sellTaxRate = self.REAL_FEE_RATE
        self.customName = ""  # 사용자가 정한 계좌 이름
        self.accountNo = ""   # 이번 실행에서 확인한 계좌번호
        self.savedNo = ""     # 저장된 매매상태의 계좌번호
        self.claimAccount = lambda engine, accountNo: None  # 같은 계좌를 거래하는 다른 엔진이 있으면 그 이름을 반환한다
        self.isHeldByOther = lambda engine, code: False  # 다른 계좌가 보유하거나 매수중인 종목인지
        self.client = None
        self.tasks = set()

        self.twMyStocks = Table("stockCode", {
            "stockCode": str, "stockName": str, "averagePrice": int, "nowPrice": int, "breakEvenPrice": int, "profit": int,
            "profitRate": float, "buyAmount": int, "nowAmount": int, "totalTax": int, "stockCount": int, "reminingCount": int,
        })
        self.twChejanStocks = Table("orderNo", {
            "chejanTime": str, "orderNo": str, "hogaGb": str, "stockCode": str, "stockName": str, "orderStatus": str,
            "nowPrice": int, "orderPrice": int, "orderCount": int, "chejanCount": int, "missCount": int,
            "oriOrderNo": str, "screenNo": str, "isCancel": bool, "recvTime": float,
        })
        self.conStocks = {}   # 감시할 종목(조건검색에 편입되었거나 자동 선정된 종목)
        self.stockNames = {}  # 종목코드별 종목명, 이름을 확인한 종목만 매매한다
        self.basePrice = {}   # 종목코드별 기준가

        # 계좌
        self.cash = 0         # 주문가능금액(진행중인 매수주문 금액을 빼기 전)
        self.todayProfit = 0  # 당일 실현손익
        self.gbMyAccount = SimpleNamespace(
            uValue1=SimpleNamespace(currentData=lambda: ""), getAccountInfo=self.getAccountInfo,
        )

        # 주문
        self.inflight = []     # 서버로 보냈지만 결과를 모르는 주문
        self.orderTags = {}    # 주문번호별 화면번호(당일)
        self.closed = {}       # 끝난 주문번호별 체결수량(늦게 도착한 이벤트 확인용)
        self.heldEvents = {}   # 주문응답보다 먼저 도착한 이벤트
        self.cancelCheck = {}  # 취소 확인을 기다리는 원주문번호와 기한
        self.balance = {}      # 마지막 잔고 이벤트(수량, 평단가, 확인기한)
        self.doubt = None      # 매도한 기록 없이 줄어든 보유종목을 다시 확인하는 중이면 그 내용
        self.unknownBuy = 0    # 체결도 취소도 확인되지 않은 매수주문이 이어진 횟수
        self.sold = collections.deque(maxlen=100)  # 최근에 매도한 (종목코드, 수량, 시각)
        self.seq = 0           # 주문/체결이 있을 때마다 증가(조회한 잔고가 최신인지 확인용)

        # 연결상태
        self.connected = False
        self.subscribed = False
        self.ready = False     # 실시간 수신과 잔고 조회가 모두 끝나 매매할 수 있는 상태
        self.statusMessage = "연결을 준비하고 있습니다."
        self.syncEvent = asyncio.Event()
        self.realEvent = asyncio.Event()
        self.registered = set()
        self.conditions = []
        self.conditionSeq = ""
        self.conditionName = ""
        self.runLock = asyncio.Lock()

        # 감시할 종목은 매일 새로 찾는다(어제 조건에 맞았던 종목을 오늘 매수하지 않도록)
        self.picker = StockPicker(os.path.join(dataDir, "daily.json"))
        self.watchDate = ""      # 감시할 종목을 찾은 날짜
        self.watchEarly = False  # 장 시작 전에 찾았으므로 시작 시각에 다시 찾아야 하는지
        self.watchTask = None
        self.watchMessage = ""

        self.logs = collections.deque(maxlen=300)
        self.logId = 0
        self.logLines = collections.deque(maxlen=5000)  # 아직 파일에 쓰지 못한 처리내역
        self.isSaveFailed = False

        # 저장된 설정과 매매상태
        self.stateFile = JsonFile(os.path.join(dataDir, "state.json"))
        self.settingFile = JsonFile(os.path.join(dataDir, "settings.json"))
        self.appSettings = AppSettings()
        self.today = self._date()
        self._load()
        self.myStrategy = InfiniteStrategy(self)
        self.saveTime = 0

    @property
    def name(self):
        return self.customName or defaultName(self.accountId)

    def rename(self, name):
        self.customName = name
        self.save()

    # 조건식 대신 자동 선정을 사용하면 그 방식
    @property
    def autoMode(self):
        return next((mode for mode, name in AUTO_MODES.items() if name == self.conditionName), None)

    # 신규매수와 추가매수를 멈춰야 하면 그 이유. 매도는 순수익이 있을 때만 하므로 멈추지 않는다
    @property
    def buyBlock(self):
        if self.doubt is not None:
            return "보유종목을 확인하지 못해 매수를 멈췄습니다. " + ("매도는 계속합니다." if self.doubt["same"] < self.RECHECK_COUNT else
                   "영웅문의 잔고에 정말 없다면 [시작]을 다시 눌러 주세요(실행중이면 먼저 정지). 매도는 계속합니다.")
        if self.unknownBuy >= self.UNKNOWN_COUNT:
            return "매수주문의 결과를 연속으로 확인하지 못해 매수를 멈췄습니다. 영웅문에서 잔고를 확인한 뒤 정지하고 다시 시작해 주세요. 매도는 계속합니다."
        return ""

    # 연결을 끊어도 되는 상태(매매하지 않고, 자동취소를 기다리는 주문도 없다)
    def isIdle(self):
        return not (self.myStrategy.isRun or self.runLock.locked() or self.inflight or self.twChejanStocks.rows)

    @staticmethod
    def _date():
        return datetime.date.today().isoformat()

    # ------------------------------------------------------------------ 저장/기록
    def _load(self):
        try:
            self.appSettings.apply(self.settingFile.load())
        except (ValueError, AttributeError) as e:
            self.log("설정", "저장된 설정을 읽을 수 없어 기본값을 사용합니다.({0})".format(e), "error")

        state = self.stateFile.load()
        self.appSettings.myStrategy.update(state.get("myStrategy", {}))
        self.conditionName = state.get("conditionName", "")
        self.customName = state.get("name", "")
        self.savedNo = state.get("accountNo", "")
        self.cash = state.get("cash", 0)
        for code, name, averagePrice, nowPrice, count in state.get("holdings", []):  # 서버의 잔고를 조회하기 전까지 매매하지 않는다
            self.setName(code, name)
            self.twMyStocks.addRows(self.calcStock({"stockCode": code, "stockName": name, "averagePrice": averagePrice,
                                                    "nowPrice": nowPrice, "stockCount": count, "reminingCount": 0}))
        if state.get("date") == self.today:  # 재매수금지 목록과 주문번호는 당일에만 유효하다
            self.appSettings.orderList.update((code, name) for code, name in state.get("orderList", []))
            self.orderTags.update(state.get("orderTags", {}))

    # 백신이나 백업 프로그램이 파일을 잡고 있어도 매매를 멈추지 않고, 잠시 뒤에 다시 저장한다
    def save(self):
        self.saveTime = time.monotonic()
        try:
            self._saveFiles()
        except OSError as e:
            self.saveTime += 1 - self.SAVE_SEC
            if not self.isSaveFailed:
                self.isSaveFailed = True
                self.log("저장", "매매상태를 파일에 저장하지 못해 계속 다시 시도합니다: {0}".format(e), "error")
        else:
            if self.isSaveFailed:
                self.isSaveFailed = False
                self.log("저장", "매매상태를 정상적으로 저장하였습니다.")

    def _saveFiles(self):
        self.settingFile.save(self.appSettings.toDict())
        self.stateFile.save({
            "date"         : self.today,
            "orderList"    : sorted(list(row) for row in self.appSettings.orderList),
            "orderTags"    : self.orderTags,
            "myStrategy"   : self.appSettings.myStrategy,
            "conditionName": self.conditionName,
            "name"         : self.customName,
            "accountNo"    : self.savedNo,
            "cash"         : self.cash,
            "holdings"     : [[row["stockCode"], row["stockName"], row["averagePrice"], row["nowPrice"], row["stockCount"]]
                              for row in self.twMyStocks.rows.values()],
        })

    def log(self, title, message, kind="info"):
        now = datetime.datetime.now()
        if self.logs and self.logs[-1]["title"] == title and self.logs[-1]["message"] == message:
            self.logs[-1].update({"time": now.strftime("%H:%M:%S"), "repeat": self.logs[-1]["repeat"] + 1})
            return

        self.logId += 1
        self.logs.append({
            "id": self.logId, "time": now.strftime("%H:%M:%S"), "title": title, "message": message, "kind": kind, "repeat": 1,
        })
        self.logLines.append("[{0}] {1}, {2}\n".format(now, title, message))
        self._writeLog()

    # 파일에 쓰지 못한 내용은 보관했다가 다음에 함께 쓴다
    def _writeLog(self):
        if not self.logLines:
            return
        try:
            logDir = os.path.join(self.dataDir, "log")
            os.makedirs(logDir, exist_ok=True)
            with open(os.path.join(logDir, datetime.date.today().strftime("%Y%m%d") + ".log"), "a", encoding="utf-8") as fileData:
                fileData.write("".join(self.logLines))
        except OSError:
            return
        self.logLines.clear()

    # 전략에서 사용하는 안내 함수
    def addConsoleSlot(self, obj):
        self.log(obj.get("sRQName") or "시스템", obj["sMsg"])

    def logError(self, title):
        self.log(title, "처리 중 오류가 발생하였습니다.\n{0}".format(traceback.format_exc()), "error")

    # ------------------------------------------------------------------ 계좌 계산
    # main.py의 calcStock과 같은 계산식
    def calcStock(self, stockInfo):
        averagePrice = float(stockInfo["averagePrice"])
        nowPrice = float(stockInfo["nowPrice"])
        stockCount = int(stockInfo["stockCount"])
        buyAmount = averagePrice * stockCount
        nowAmount = nowPrice * stockCount
        buyTax = int(buyAmount * self.buyTaxRate / 10) * 10
        sellTax = int(nowAmount * self.sellTaxRate / 10) * 10
        tax = int(nowAmount * self.taxRate)

        buyAmount = buyAmount + buyTax
        nowAmount = nowAmount - sellTax - tax
        return {
            "stockCode"     : stockInfo["stockCode"][-6:],
            "stockName"     : stockInfo["stockName"],
            "averagePrice"  : int(averagePrice),
            "nowPrice"      : int(nowPrice),
            "breakEvenPrice": int(averagePrice + int((buyTax + sellTax + tax) / stockCount)),
            "profit"        : nowAmount - buyAmount,
            "profitRate"    : round((nowAmount - buyAmount) / buyAmount * 100, 2) if buyAmount > 0 else 0,
            "buyAmount"     : buyAmount,
            "nowAmount"     : nowAmount,
            "totalTax"      : buyTax + sellTax + tax,
            "stockCount"    : stockCount,
            "reminingCount" : stockInfo["reminingCount"],
        }

    # 자본금 한도를 설정했다면, 계좌에 돈이 더 있어도 한도까지만 사용한다
    def getAccountInfo(self):
        amount = self.cash
        if self.appSettings.vCapitalLimit > 0:
            amount = min(amount, self.appSettings.vCapitalLimit - sum(self.twMyStocks.getColumnDatas("buyAmount")))
        return {"vOrderableAmount": amount, "vTotalNowAmount": sum(self.twMyStocks.getColumnDatas("nowAmount"))}

    # 매도가능수량 = 보유수량 - 미체결 매도수량 - 접수대기 매도수량
    def refreshRemaining(self, code):
        stock = self.twMyStocks.rows.get(code)
        if stock is not None:
            selling = sum(row["missCount"] for row in self.twChejanStocks.rows.values()
                          if row["stockCode"] == code and row["hogaGb"] == "-매도")
            selling += self.myStrategy.orderInfo.get((code, 2), {"nQty": 0})["nQty"]
            stock["reminingCount"] = max(0, stock["stockCount"] - selling)

    def setStock(self, code, averagePrice, nowPrice, stockCount):
        self.twMyStocks.addRows(self.calcStock({
            "stockCode": code, "stockName": self.stockNames.get(code, code), "averagePrice": averagePrice,
            "nowPrice": nowPrice, "stockCount": stockCount, "reminingCount": 0,
        }))
        self.refreshRemaining(code)

    def setName(self, code, name):
        name = str(name or "").strip()
        if name:
            self.stockNames.setdefault(code, name)

    def unban(self, code):
        for row in [row for row in self.appSettings.orderList if row[0] == code]:
            self.appSettings.orderList.discard(row)

    # ------------------------------------------------------------------ 시작/종료
    def spawn(self, coroutine):
        async def run():
            try:
                await coroutine
            except Exception:
                self.logError("시스템")

        task = asyncio.create_task(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        task.add_done_callback(lambda _: coroutine.close())  # 시작하기 전에 취소된 경우
        return task

    async def open(self, client):
        self.client = client
        client.onLogin = self._checkAccount
        client.onConnect = self._onConnect
        client.onDisconnect = self._onDisconnect
        client.onReal = self.onReal
        client.onStatus = self._onStatus
        await client.open()
        for coroutine in (client.run(), self._syncLoop(), self._realLoop(), self._timerLoop()):
            self.spawn(coroutine)

    async def close(self):
        self.myStrategy.isRun = False
        self.save()
        # 전송중인 주문의 결과(주문번호)를 받아서 저장한 뒤에 종료한다
        for _ in range(50):
            if not self.inflight:
                break
            await asyncio.sleep(0.1)
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.client is not None:
            await self.client.close()
        for _ in range(10):  # 다른 프로그램이 파일을 잡고 있다면 잠시 기다린다
            self.save()
            self._writeLog()
            if not self.isSaveFailed and not self.logLines:
                break
            await asyncio.sleep(0.2)

    def _onStatus(self, message):
        self.statusMessage = message
        self.log("연결", message)

    # 키 파일의 이름과 관계없이 실제 계좌번호를 확인하여, 한 계좌를 두 번 거래하지 않게 한다
    async def _checkAccount(self):
        if self.accountNo:
            return
        accountNo = ""
        await self.client.ensureToken()  # 인증을 거절당하면(IP 미등록 등) 계좌를 확인하지 않은 채로 넘어가지 않는다
        try:
            data, _ = await self.client.request("ka00001", {})
            accountNo = str(data.get("acctNo") or "").strip()
        except KiwoomError as e:
            if e.code in (None, RATE_LIMIT, INVALID_TOKEN):
                raise
        if not accountNo:
            self.log("연결", "서버에서 계좌번호를 확인하지 못해 키 파일 이름으로 구분합니다.", "error")

        owner = self.claimAccount(self, accountNo or self.savedNo or self.accountId)
        if owner is not None:
            raise KiwoomError("'{0}'에서 이미 거래하는 계좌입니다. 키 파일을 확인해 주세요.".format(owner))
        if accountNo and self.savedNo not in ("", accountNo):  # 같은 이름의 파일에 다른 계좌의 키를 넣은 경우
            self.appSettings.orderList.clear()
            self.appSettings.myStrategy.clear()
            self.orderTags.clear()
            self.twMyStocks.rows.clear()
            self.doubt = None
            self.log("연결", "키의 계좌가 바뀌어 이전 계좌의 매매상태를 비웠습니다. 설정은 그대로 사용합니다.")
        self.savedNo = accountNo or self.savedNo
        self.accountNo = accountNo or self.savedNo or self.accountId
        self.save()

    async def _onConnect(self):
        self.connected = True
        self._onStatus("{0} 서버에 연결되었습니다.".format(self.client.modeName))
        try:
            while True:
                try:
                    # 주문체결, 잔고, 장운영시간. 체결을 놓치지 않도록 잔고 조회보다 먼저 등록한다
                    await self.client.call({"trnm": "REG", "grp_no": "1", "refresh": "1",
                                            "data": [{"item": [""], "type": ["00", "04", "0s"]}]})
                    break
                except KiwoomError as e:
                    self.log("연결", "실시간 등록 실패: {0}".format(e), "error")
                    await asyncio.sleep(5)
            self.subscribed = True
            self.requestSync()
            self.realEvent.set()

            try:
                await self.refreshConditions()
            except KiwoomError as e:
                self.log("조건검색", "조건식 목록을 불러오지 못했습니다: {0}".format(e), "error")

            # 매매중에 연결이 끊어졌던 경우 조건검색을 다시 등록한다(날짜가 바뀌었다면 장 시작 시각에 등록한다)
            while self.myStrategy.isRun and self.autoMode is None and self.watchDate == self.today:
                try:
                    await self._openCondition()
                    break
                except KiwoomError as e:
                    self.log("조건검색", "조건검색을 다시 시작하지 못해 1분 뒤에 재시도합니다: {0}".format(e), "error")
                    await asyncio.sleep(60)
        except Exception:
            self.logError("연결")
            await asyncio.sleep(10)
            if self.client.socket is not None:
                await self.client.socket.close()  # 준비를 마치지 못한 연결은 끊고 처음부터 다시 연결한다

    def _onDisconnect(self):
        self.connected = self.subscribed = self.ready = False
        self.registered = set()  # 끊어진 연결에서 등록하던 결과가 새 연결에 섞이지 않도록 새로 만든다
        self.seq += 1            # 조회하고 있던 잔고도 사용하지 않는다(끊어진 동안의 체결을 모른다)

    # ------------------------------------------------------------------ 감시할 종목
    @staticmethod
    def _clock():
        return datetime.datetime.now().strftime("%H%M")

    # 매일 감시할 종목을 새로 찾는 시각
    def _watchTime(self):
        startTime = str(self.appSettings.vRunStartTime)
        return startTime if self.autoMode is None else min(AUTO_PICK_TIME, startTime)

    def _clearWatch(self):
        if self.watchTask is not None:
            self.watchTask.cancel()
            self.watchTask = None
        self.watchDate = self.watchMessage = ""
        self.myStrategy.conStrategy.clear()
        self.conStocks.clear()
        self.realEvent.set()

    def _startWatch(self):
        if self.watchTask is not None:
            self.watchTask.cancel()
        self.watchMessage = "감시할 종목을 찾고 있습니다."
        self.watchTask = self.spawn(self._watch())

    async def _watch(self):
        while True:
            today, isEarly = self.today, self._clock() < self._watchTime()
            try:
                if self.autoMode is None:
                    await self._renewCondition()
                else:
                    await self._pickStocks()
                if today == self.today:
                    self.watchDate, self.watchEarly, self.watchMessage = today, isEarly, ""
                    return
                continue
            except (KiwoomError, UncertainError) as e:
                self.log("종목 선정", "실패하여 {0}초 뒤에 다시 시도합니다: {1}".format(self.RETRY_SEC, e), "error")
            except Exception:
                self.logError("종목 선정")
            self.watchDate, self.watchMessage = "", "감시할 종목을 찾지 못해 잠시 뒤에 다시 시도합니다."
            await asyncio.sleep(self.RETRY_SEC)

    async def _pickStocks(self):
        def onProgress(done, total):
            self.watchMessage = "감시할 종목을 고르고 있습니다. ({0}/{1})".format(done, total)

        rows, message = await self.picker.pick(self.client, self.autoMode, self.appSettings, self.today, onProgress)
        old, self.conStocks = self.conStocks, {}
        for code, name in reversed(rows):  # 화면에는 나중에 넣은 종목부터 표시한다
            self.setName(code, name)
            self.conStocks[code] = old.get(code) or self._newConStock(code)
        self.realEvent.set()
        self.log("종목 선정", message)

    async def _renewCondition(self):
        if not self.subscribed:
            raise KiwoomError("서버와 연결이 끊어져 있습니다.")
        try:
            await self.client.call({"trnm": "CNSRCLR", "seq": self.conditionSeq})
        except KiwoomError:
            pass  # 다시 연결하면서 이미 해제된 경우
        self.myStrategy.conStrategy.clear()
        self.conStocks.clear()
        self.watchDate = self.today  # 등록하는 동안 편입되는 종목도 받는다
        await self._openCondition()
        self.realEvent.set()
        self.log("종목 선정", "'{0}' 조건검색을 오늘 기준으로 새로 시작하였습니다.".format(self.conditionName))

    @staticmethod
    def _newConStock(code):
        return {"stockCode": code, "nowPrice": 0, "changeRate": 0.0, "tradeCount": 0, "tradeStrength": 0.0}

    async def refreshConditions(self):
        data = await self.client.call({"trnm": "CNSRLST"})
        self.conditions = [{"seq": str(row[0]).strip(), "name": str(row[1]).strip()} for row in data.get("data") or []]

    async def _openCondition(self):
        # 조건식 번호는 영웅문에서 수정하면 바뀔 수 있어 이름으로 찾는다
        seqs = [row["seq"] for row in self.conditions if row["name"] == self.conditionName]
        if not seqs:
            raise KiwoomError("조건식을 찾을 수 없습니다: {0}".format(self.conditionName))
        self.conditionSeq = seqs[0]
        data = await self.client.call({"trnm": "CNSRREQ", "seq": self.conditionSeq, "search_type": "1", "stex_tp": "K"})
        for row in data.get("data") or []:
            self._addConStock(stockCode(row.get("jmcode")))

    # 조건에서 이탈한 종목도 계속 감시한다. 실시간 등록 한도를 넘으면 오래된 종목부터 제외한다
    def _addConStock(self, code):
        if len(code) != 6:
            return
        if code not in self.conStocks:
            self.conStocks[code] = self._newConStock(code)
            using = set(self.twMyStocks.rows) | {row["stockCode"] for row in self.twChejanStocks.rows.values()}
            for oldCode in list(self.conStocks):
                if len(using | set(self.conStocks)) <= MAX_REAL_STOCKS:
                    break
                if oldCode not in using and oldCode != code and (oldCode, 1) not in self.myStrategy.orderQueue:
                    del self.conStocks[oldCode]
            self.realEvent.set()

    # isConfirmed: 실제 돈으로 거래한다는 안내를 사용자가 확인했는지(실전투자에서만 필요하다)
    async def start(self, seq, isConfirmed=False):
        async with self.runLock:
            if self.myStrategy.isRun:
                raise ValueError("이미 자동매매가 실행중입니다.")
            if self.isReal and isConfirmed is not True:
                raise ValueError("실전투자는 화면의 안내를 확인한 뒤에 시작할 수 있습니다.")
            if not self.ready:
                raise ValueError("서버 연결과 잔고 조회가 끝난 뒤에 시작할 수 있습니다.")
            names = [row["name"] for row in self._watchModes() if row["seq"] == str(seq)]
            if not names:
                raise ValueError("종목을 고르는 방식을 선택해 주세요.")

            self.conditionName = names[0]
            if self.autoMode is None:
                try:
                    await self._openCondition()
                except KiwoomError as e:
                    self.conStocks.clear()
                    raise ValueError("조건검색을 시작하지 못했습니다: {0}".format(e)) from None
                self.watchDate, self.watchEarly = self.today, self._clock() < self._watchTime()
            self.myStrategy.isRun = True
            self.unknownBuy = 0
            if self.doubt is not None and self.doubt["same"] >= self.RECHECK_COUNT:
                self.doubt["isConfirmed"] = True  # 안내를 본 사용자가 잔고를 확인하고 다시 시작하였다
                self.requestSync()
            self.save()
            self.log("자동매매", "'{0}' {1} 자동매매를 시작합니다.".format(self.conditionName, "조건으로" if self.autoMode is None else "방식으로"))
            if self.autoMode is not None:
                self._startWatch()  # 종목을 고르는 동안에도 보유종목은 매매한다

    # 종목을 고르는 방식: 자동 선정과 영웅문에서 저장한 조건식
    def _watchModes(self):
        return [{"seq": mode, "name": name} for mode, name in AUTO_MODES.items()] + self.conditions

    async def stop(self):
        async with self.runLock:
            if not self.myStrategy.isRun:
                return
            self.myStrategy.isRun = False
            self._clearWatch()
            self.log("자동매매", "자동매매를 정지하였습니다. 미체결 주문은 설정한 시간이 지나면 취소됩니다.")
            if self.autoMode is None:
                try:
                    await self.client.call({"trnm": "CNSRCLR", "seq": self.conditionSeq})
                except KiwoomError:
                    pass  # 연결이 끊어졌다면 조건검색도 이미 해제된 상태이다

    # 실행중에도 매매상태는 유지하고 설정값만 바꾼다
    def applySettings(self, values):
        old = self.appSettings.toDict()
        self.appSettings.apply(values)
        stateKeys = ("isRun", "newBuyWait")
        for key, value in vars(InfiniteStrategy(self)).items():
            if type(value) in (bool, int, float, str) or key in ("startTime", "endTime"):
                if key not in stateKeys:
                    setattr(self.myStrategy, key, value)
        self.save()
        self.log("설정", "설정을 저장하였습니다.")
        isPickChanged = any(key.startswith("vPick") and value != old[key] for key, value in self.appSettings.toDict().items())
        isPicking = self.watchTask is not None and not self.watchTask.done()
        if isPickChanged and self.myStrategy.isRun and self.autoMode is not None and (isPicking or self.watchDate == self.today):
            self._startWatch()  # 아직 고를 시각이 되지 않았다면 그때 새 기준으로 고른다

    # ------------------------------------------------------------------ 실시간 데이터
    def onReal(self, realType, item, values):
        try:
            if realType == "0B":
                self._tick(stockCode(values.get("9001") or item), values)
            elif realType == "00":
                self._orderEvent(values)
            elif realType == "04":
                self._balanceEvent(values)
            elif realType == "02":
                if values.get("843") == "I" and str(values.get("841", "")).strip() == self.conditionSeq \
                        and self.myStrategy.isRun and self.autoMode is None and self.watchDate == self.today:
                    self._addConStock(stockCode(values.get("9001")))
            elif realType == "0s":
                state = MARKET_STATE.get(str(values.get("215", "")).strip())
                if state:
                    self.log("장운영", "{0} (서버시간 {1}, 남은시간 {2})".format(state, values.get("20", ""), values.get("214", "")))
        except Exception:
            self.logError("실시간 데이터({0})".format(realType))
            self.requestSync()

    def _tick(self, code, values):
        price = abs(toInt(values.get("10")))
        if price <= 0:
            return

        stock = self.twMyStocks.rows.get(code)
        if stock is not None:
            self.twMyStocks.addRows(self.calcStock({**stock, "nowPrice": price}))
        for row in self.twChejanStocks.rows.values():
            if row["stockCode"] == code:
                row["nowPrice"] = price
        if code in self.conStocks:
            self.conStocks[code].update({
                "nowPrice": price, "changeRate": toFloat(values.get("12")), "tradeCount": toInt(values.get("13")),
                "tradeStrength": toFloat(values.get("228")),
            })

        if self.myStrategy.isRun and self.ready and code in self.stockNames:
            obj = {
                "stockCode": code, "f9001": code, "f302": self.stockNames[code], "f307": str(self.basePrice.get(code, 0)),
                "f10": str(price), "f11": values.get("11", "0"), "f12": values.get("12", "0"), "f13": values.get("13", "0"),
                "f15": str(toInt(values.get("15"))), "f228": values.get("228", "0"),
            }
            self.myStrategy.dataAnalysis(obj)
            if code in self.conStocks and not self.buyBlock and not self.isHeldByOther(self, code):
                self.myStrategy.buyStrategy(obj)
            if stock is not None and stock["averagePrice"] > 0:
                self.myStrategy.sellStrategy(obj)

    # ------------------------------------------------------------------ 주문
    # 전략에서 호출한다. 실제 전송은 비동기로 처리하므로 서버의 거부는 orderReject로 전달한다
    def sendOrder(self, params):
        if not self.ready or (params["nOrderType"] == 1 and self.buyBlock):
            return -1
        order = {**params, "sCode": stockCode(params["sCode"]), "nQty": int(params["nQty"]), "nPrice": int(params["nPrice"]), "uncertain": 0}
        if self.autoMode is not None:
            order["reason"] = order["reason"].replace("조건검색", "자동 선정")
        self.inflight.append(order)
        self.seq += 1
        self.spawn(self._runOrder(order))
        self.log(SCREEN_NAME.get(order["sScrNo"], "주문") if order["nOrderType"] in (1, 2) else SIDE_NAME[order["nOrderType"]],
                 "{0} {1:,}주 × {2:,}원 신청 - {3}".format(order["sRQName"], order["nQty"], order["nPrice"], order["reason"]), "order")
        self.save()
        return 0

    # 서버로 보내기 직전에 확인한다(호출한도 때문에 대기하는 동안 상황이 바뀔 수 있다)
    def _guard(self, order):
        if not self.ready:
            return "서버와 연결이 끊어져 주문하지 않았습니다."
        if order["nOrderType"] == 1 and self.buyBlock:
            return self.buyBlock
        if order["nOrderType"] in (1, 2):
            return None if self.myStrategy.isRun else "자동매매가 정지되어 주문하지 않았습니다."
        return None if order["sOrgOrderNo"] in self.twChejanStocks.rows else "이미 처리된 주문입니다."

    async def _runOrder(self, order):
        side = order["nOrderType"]
        try:
            # 취소수량 0은 남은 수량 전부를 뜻한다
            no = await self.client.order(side, order["sCode"], order["nQty"] if side in (1, 2) else 0, order["nPrice"],
                                         order.get("sOrgOrderNo", ""), lambda: self._guard(order))
        except KiwoomError as e:
            self._orderFail(order, e)
        except Exception as e:
            if not isinstance(e, UncertainError):
                self.logError("주문")
            # 접수되었을 수 있으므로 잠금을 유지하고(중복주문 방지), 서버의 잔고와 미체결 목록으로 결과를 확인한다
            order["uncertain"] = time.monotonic()
            self.log("주문확인", "{0} {1} 결과를 받지 못해 서버에서 확인합니다: {2}".format(order["sRQName"], SIDE_NAME[side], e), "error")
            self._replay(order["sCode"])
            self.requestSync()
        else:
            if order in self.inflight:
                self._orderOk(order, no)

    def _orderFail(self, order, error):
        code, side = order["sCode"], order["nOrderType"]
        self.inflight.remove(order)
        self.seq += 1
        self.myStrategy.orderReject(code, side)
        if error.code is None and order["sScrNo"] == "3001" and side == 1:
            self.unban(code)  # 서버로 보내지 않은 주문이므로 재매수금지 대상이 아니다
        self.refreshRemaining(code)
        self.log("주문거부", "{0} {1}: {2}".format(order["sRQName"], SIDE_NAME[side], error), "error")
        self._replay(code)
        if error.code is not None or side in (3, 4):
            self.requestSync()  # 잔고나 미체결 내역이 서버와 다를 수 있다
        self.save()

    def _orderOk(self, order, no):
        code, side = order["sCode"], order["nOrderType"]
        self.inflight.remove(order)
        self.seq += 1
        if side in (1, 2):
            self.orderTags[no] = order["sScrNo"]
            if no in self.twChejanStocks.rows:
                self.twChejanStocks.rows[no]["screenNo"] = order["sScrNo"]
            elif no not in self.closed:
                self._addOrder(no, side, code, order["nPrice"], order["nQty"], 0)
            self.myStrategy.orderAccept(code, side)
            self.refreshRemaining(code)
        elif order["sOrgOrderNo"] in self.twChejanStocks.rows:
            self.cancelCheck[order["sOrgOrderNo"]] = time.monotonic() + self.CONFIRM_SEC
        self.save()
        self._replay(code)

    def _addOrder(self, no, side, code, price, count, filled):
        self.twChejanStocks.addRows({
            "chejanTime": datetime.datetime.now().strftime("%H:%M:%S"), "orderNo": no, "hogaGb": "+매수" if side == 1 else "-매도",
            "stockCode": code, "stockName": self.stockNames.get(code, code), "orderStatus": "체결" if filled else "접수",
            "nowPrice": price, "orderPrice": price, "orderCount": count, "chejanCount": filled, "missCount": count - filled,
            "screenNo": self.orderTags.get(no, ""), "recvTime": time.monotonic(),
        })
        self.realEvent.set()

    # 주문응답을 기다리느라 보관했던 이벤트를 처리한다
    def _replay(self, code):
        for values in self.heldEvents.pop(code, []):
            self._orderEvent(values)

    # 주문체결(00) 이벤트
    def _orderEvent(self, values):
        self.seq += 1
        no, orgNo = orderNo(values.get("9203")), orderNo(values.get("904"))
        code = stockCode(values.get("9001"))
        kind = str(values.get("905", "")).strip()
        status = str(values.get("913", "")).strip()
        isReject = status == "거부" or str(values.get("919", "")).strip(" 0") != ""
        self.setName(code, values.get("302"))

        if "정정" in kind:  # 이 프로그램은 정정주문을 하지 않는다(영웅문에서 직접 정정한 주문)
            self.requestSync()
            return

        if "취소" in kind:
            if isReject:
                self.myStrategy.orderReject(code, 3 if "매수" in kind else 4)
                self.log("주문거부", "{0}({1}) {2} 거부".format(self.stockNames.get(code, code), code, kind), "error")
                self.requestSync()
            elif status in ("확인", "취소"):
                self._cancelOrder(orgNo)
            elif orgNo in self.twChejanStocks.rows:
                self.cancelCheck[orgNo] = time.monotonic() + self.CONFIRM_SEC
            return

        side = 1 if "매수" in kind else 2
        filled, left = toInt(values.get("911")), toInt(values.get("902"))
        if no in self.closed:
            if filled > self.closed[no]:
                self._resetUnknownBuy()
                self.requestSync()
            return

        row = self.twChejanStocks.rows.get(no)
        if row is None:
            for order in self.inflight:
                if order["sCode"] == code and order["nOrderType"] == side:
                    # 응답을 받지 못한 주문은 내용이 같은 이벤트로 접수된 것을 알 수 있다
                    if order["uncertain"] and order["nQty"] == toInt(values.get("900")) and order["nPrice"] == toInt(values.get("901")):
                        self._orderOk(order, no)
                        self._orderEvent(values)
                    else:
                        self.heldEvents.setdefault(code, []).append(values)
                    return
            if isReject:
                self.log("주문거부", "{0}({1}) {2} 거부".format(self.stockNames.get(code, code), code, kind), "error")
            elif status == "접수" and filled == 0 and left > 0:
                self._addOrder(no, side, code, toInt(values.get("901")), toInt(values.get("900")), 0)  # 영웅문 등에서 직접 주문
                self.refreshRemaining(code)
            else:
                self.requestSync()
            return

        if isReject:  # 접수된 뒤에 거부된 주문
            self.twChejanStocks.delRows(no)
            self.closed[no] = row["chejanCount"]
            if row["screenNo"]:
                self.myStrategy.orderInfo[(code, side)] = {"nQty": row["missCount"], "nPrice": row["orderPrice"], "sScrNo": row["screenNo"]}
                self.myStrategy.orderReject(code, side)
            self.refreshRemaining(code)
            self.log("주문거부", "{0}({1}) {2} 거부".format(row["stockName"], code, kind), "error")
            self.requestSync()
            return

        delta = filled - row["chejanCount"]
        if delta > 0:
            row.update({"chejanCount": filled, "orderStatus": "체결", "recvTime": time.monotonic()})
            price = toInt(values.get("914")) if toInt(values.get("915")) == delta else 0
            self._fill(row, delta, abs(price or toInt(values.get("910")) or row["orderPrice"]))
        row["missCount"] = 0 if left == 0 else row["orderCount"] - row["chejanCount"]
        if row["chejanCount"] >= row["orderCount"]:
            self.twChejanStocks.delRows(no)
            self.closed[no] = row["chejanCount"]
            self.cancelCheck.pop(no, None)
            self.realEvent.set()
        elif left == 0 or status == "취소":
            self._cancelOrder(no)  # 취소된 주문은 남은 수량이 0인 원주문을 다시 전송해 준다
        self.refreshRemaining(code)
        if delta > 0:
            self.save()

    # 체결된 수량만큼 잔고와 주문가능금액을 바꾼다
    def _fill(self, row, count, price):
        code, isBuy = row["stockCode"], row["hogaGb"] == "+매수"
        self._resetUnknownBuy()
        stock = self.twMyStocks.rows.get(code)
        base = {"stockCode": code, "stockName": row["stockName"], "nowPrice": price, "stockCount": count, "reminingCount": 0}
        message = "{0}({1}) {2:,}주 × {3:,}원 체결 (주문번호 {4}, 남은수량 {5:,}주)".format(
            row["stockName"], code, count, price, row["orderNo"], row["orderCount"] - row["chejanCount"])

        if isBuy:
            self._addCash(-self.calcStock({**base, "averagePrice": price})["buyAmount"])
            oldCount, oldPrice = (stock["stockCount"], stock["averagePrice"]) if stock is not None else (0, 0)
            # 평단가는 올림해서 넣고, 곧이어 오는 잔고 이벤트의 값으로 바꾼다
            averagePrice = math.ceil((oldCount * oldPrice + count * price) / (oldCount + count))
            self.setStock(code, averagePrice, price, oldCount + count)
            self.myStrategy.newBuying.discard(code)
            self.realEvent.set()
        elif stock is not None:
            trade = self.calcStock({**base, "averagePrice": stock["averagePrice"]})
            self._addCash(trade["nowAmount"])
            self.sold.append((code, count, time.monotonic()))
            self.todayProfit += trade["profit"]
            message += " 손익 {0:+,}원({1:+.2f}%)".format(int(trade["profit"]), trade["profitRate"])
            if stock["stockCount"] > count:
                self.setStock(code, stock["averagePrice"], stock["nowPrice"], stock["stockCount"] - count)
            else:
                self._removeStock(code)
        else:
            self.requestSync()
        self.log(SCREEN_NAME.get(row["screenNo"], "직접주문") + " 체결", message, "buy" if isBuy else "sell")

        if code in self.balance:
            self._applyBalance(code)

    def _addCash(self, amount):
        self.cash += amount
        if self.doubt is not None:  # 확인하는 동안 체결된 금액을 프로그램 밖에서 매도한 금액으로 보지 않는다
            self.doubt["cash"] += amount

    # 체결을 정상적으로 확인하였다. 이미 매수를 멈췄다면 사용자가 잔고를 확인하고 다시 시작할 때까지 유지한다
    def _resetUnknownBuy(self):
        if self.unknownBuy < self.UNKNOWN_COUNT:
            self.unknownBuy = 0

    # 전량매도된 종목은 전략상태(추가매수 횟수 등)도 삭제한다
    def _removeStock(self, code):
        self.twMyStocks.delRows(code)
        self.appSettings.myStrategy.pop(code, None)
        self.myStrategy.addBuyBase.pop(code, None)
        self.myStrategy.lackNotice.discard(code)
        self.balance.pop(code, None)
        self.realEvent.set()

    # 취소가 확인된 주문을 정리하고 전략상태를 되돌린다
    def _cancelOrder(self, no):
        row = self.twChejanStocks.rows.get(no)
        if row is None:
            return
        code, filled = row["stockCode"], row["chejanCount"]
        self.twChejanStocks.delRows(no)
        self.closed[no] = filled
        self.cancelCheck.pop(no, None)

        if row["hogaGb"] == "+매수":
            self.myStrategy.newBuying.discard(code)
            self.myStrategy.addBuyBase.pop(code, None)
            if filled == 0 and row["screenNo"] == "3001":
                self.unban(code)
        # 추가매수가 일부라도 체결되었다면 평단가가 바뀌었으므로 추가매수 횟수를 유지한다
        countKey, strategy = COUNT_KEY.get(row["screenNo"]), self.appSettings.myStrategy.get(code)
        if countKey and strategy is not None and (row["hogaGb"] == "-매도" or filled == 0):
            strategy[countKey] = max(0, strategy.get(countKey, 0) - 1)

        self.refreshRemaining(code)
        self.realEvent.set()
        self.log("주문취소", "{0}({1}) {2} {3:,}주 취소 (주문번호 {4}, 체결 {5:,}주)".format(
            row["stockName"], code, row["hogaGb"][1:], row["orderCount"] - filled, no, filled), "order")
        self.save()

    # 잔고(04) 이벤트: 서버가 계산한 평단가를 반영하고, 보유수량이 맞는지 확인한다
    def _balanceEvent(self, values):
        code = stockCode(values.get("9001"))
        self.seq += 1
        self.setName(code, values.get("302"))
        self.balance[code] = (abs(toInt(values.get("930"))), abs(toInt(values.get("931"))), time.monotonic() + self.BALANCE_SEC)
        self._applyBalance(code)

    def _applyBalance(self, code):
        count, averagePrice, _ = self.balance[code]
        stock = self.twMyStocks.rows.get(code)
        if (stock["stockCount"] if stock is not None else 0) == count:
            del self.balance[code]
            if stock is not None and averagePrice > 0:
                self.setStock(code, averagePrice, stock["nowPrice"], count)

    # ------------------------------------------------------------------ 서버 잔고와 맞추기
    def requestSync(self):
        self.syncEvent.set()

    async def _syncLoop(self):
        while True:
            try:
                await asyncio.wait_for(self.syncEvent.wait(), self.SYNC_SEC)
            except asyncio.TimeoutError:
                pass
            self.syncEvent.clear()
            if not self.subscribed:
                continue
            try:
                isDone = await self._sync()
            except (KiwoomError, UncertainError) as e:
                self.log("잔고조회", "실패하여 다시 조회합니다: {0}".format(e), "error")
                isDone = False
                await asyncio.sleep(3)
            except Exception:
                self.logError("잔고조회")
                isDone = False
                await asyncio.sleep(10)
            if not isDone:
                self.requestSync()
                await asyncio.sleep(0.5)

    # 조회하는 동안 주문이나 체결이 있었다면 이미 지난 정보이므로 다시 조회한다
    async def _sync(self):
        while any(not order["uncertain"] for order in self.inflight):
            await asyncio.sleep(0.1)
        wait = max([order["uncertain"] + self.UNCERTAIN_SEC - time.monotonic() for order in self.inflight] or [0])
        if wait > 0:
            await asyncio.sleep(wait)

        seq, balanceInfo = self.seq, {}
        profitDate = datetime.date.today().strftime("%Y%m%d")
        holdings, (cashInfo, _), pendings, profitInfo = await asyncio.gather(
            self.client.requestList("kt00004", {"qry_tp": "0", "dmst_stex_tp": "KRX"}, "stk_acnt_evlt_prst", balanceInfo),
            self.client.request("kt00011", {"stk_cd": "005930", "uv": ""}),
            self.client.requestList("ka10075", {"all_stk_tp": "0", "trde_tp": "0", "stk_cd": "", "stex_tp": "0"}, "oso"),
            self._requestProfit(profitDate),
        )
        await asyncio.sleep(self.SETTLE_SEC)
        if seq != self.seq or not self.subscribed:
            return False
        self._applySync(holdings, balanceInfo, cashInfo, pendings, profitInfo)
        return True

    # 당일 실현손익은 화면에 표시만 하므로 실패해도 매매에 영향을 주지 않는다
    async def _requestProfit(self, date):
        try:
            data, _ = await self.client.request("ka10074", {"strt_dt": date, "end_dt": date})
            return toInt(data.get("rlzt_pl"))
        except (KiwoomError, UncertainError):
            return None

    # 매도한 기록이 없는데 보유종목이 없어지거나 줄었다면 바로 믿지 않는다. 믿으면 그 종목의 추가매수 자금으로 다른 종목을 사게 된다.
    # 매수를 멈추고 다시 조회하여, 같은 응답이 이어지고 판 만큼 주문가능금액도 늘었거나 사용자가 다시 시작한 경우에만 받아들인다
    # held: 서버가 알려준 보유종목, server: 서버의 미체결 목록, cash: 서버의 주문가능금액, 반환값: 기존 잔고를 유지할 종목코드
    def _checkHoldings(self, held, server, balanceInfo, cash):
        known = {code: row["stockCount"] for code, row in self.twMyStocks.rows.items()}
        for no, row in self.twChejanStocks.rows.items():  # 알림을 받지 못했을 뿐 매도주문이 체결되었을 수 있는 수량
            if row["hogaGb"] == "-매도" and row["stockCode"] in known:
                known[row["stockCode"]] -= max(0, row["missCount"] - (server[no][3] - server[no][4] if no in server else 0))
        for order in self.inflight:
            if order["nOrderType"] == 2 and order["sCode"] in known:
                known[order["sCode"]] -= order["nQty"]
        for code, count, soldTime in self.sold:  # 방금 매도한 수량이 서버의 잔고에 늦게 반영되었을 수 있다
            if code in known and time.monotonic() - soldTime < self.SOLD_SEC:
                known[code] -= count

        # 보유종목이 없다는 응답은 총매입금액도 0일 때만 정상이다
        isValid = bool(held) or (str(balanceInfo.get("tot_pur_amt") or "").strip() != "" and toInt(balanceInfo["tot_pur_amt"]) == 0)
        counts = {code: held[code][2] if code in held else 0 for code in known}
        lost = {code: counts[code] for code in known if counts[code] < known[code] or not isValid}
        if isValid and not lost:
            if self.doubt is not None:
                self.doubt = None
                self.log("잔고확인", "보유종목을 확인하였습니다. 매수를 다시 할 수 있습니다.")
            return set()

        names = ", ".join("{0}({1})".format(self.stockNames.get(code, code), code) for code in lost)
        if self.doubt is None:
            self.doubt = {"lost": None, "same": 0, "tries": 0, "cash": self.cash, "isConfirmed": False}
            self.log("잔고확인", ("매도한 기록이 없는데 서버의 잔고에서 보유종목이 없어지거나 줄었습니다: {0}.".format(names) if lost else
                              "서버가 보유종목을 알려주지 않았습니다.") + " 매수를 멈추고 다시 조회합니다. 매도는 계속합니다.", "error")
        doubt = self.doubt
        if doubt["lost"] != lost:
            doubt.update({"lost": lost, "same": 0, "isConfirmed": False})
        doubt["same"] = doubt["same"] + 1 if isValid else 0
        cash += sum(price * (count - filled) * (1 + self.buyTaxRate) for side, _, price, count, filled in server.values() if side == 1)
        soldAmount = sum(self.twMyStocks.rows[code]["nowPrice"] * (known[code] - count) for code, count in lost.items())
        if doubt["same"] >= self.RECHECK_COUNT:
            if doubt["isConfirmed"] or cash - doubt["cash"] >= soldAmount * 0.5:
                self.doubt = None
                self.log("잔고확인", "프로그램 밖에서 매도한 것으로 확인하여 잔고에 반영하였습니다: {0}".format(names))
                return set()
            if doubt["same"] == self.RECHECK_COUNT:
                self.log("잔고확인", self.buyBlock, "error")
        doubt["tries"] += 1
        doubt["retry"] = time.monotonic() + self.RECHECK_SEC * doubt["tries"]
        return set(lost)

    def _applySync(self, holdings, balanceInfo, cashInfo, pendings, profit):
        strategy = self.myStrategy
        oldCount = {code: row["stockCount"] for code, row in self.twMyStocks.rows.items()}
        held = {}
        for row in holdings:
            code, count = stockCode(row.get("stk_cd")), toInt(row.get("rmnd_qty"))
            if len(code) == 6 and count > 0:
                self.setName(code, row.get("stk_nm"))
                held[code] = (abs(toInt(row.get("avg_prc"))), abs(toInt(row.get("cur_prc"))), count)

        server = {}
        for row in pendings:
            no, kind, left = orderNo(row.get("ord_no")), str(row.get("io_tp_nm", "")), toInt(row.get("oso_qty"))
            if no and left > 0 and "취소" not in kind:
                code, count = stockCode(row.get("stk_cd")), toInt(row.get("ord_qty"))
                self.setName(code, row.get("stk_nm"))
                server[no] = (1 if "매수" in kind else 2, code, abs(toInt(row.get("ord_pric"))), count, count - left)

        cash = toInt(cashInfo.get("min_ord_alow_amt"))
        for code in self._checkHoldings(held, server, balanceInfo, cash):
            stock = self.twMyStocks.rows[code]
            held[code] = (stock["averagePrice"], stock["nowPrice"], stock["stockCount"])

        # 보유수량의 변화로 주문이 체결되었는지 판단한다
        def isFilled(code, side):
            diff = held.get(code, (0, 0, 0))[2] - oldCount.get(code, 0)
            return diff > 0 if side == 1 else diff < 0

        # 1. 응답을 받지 못한 주문의 결과를 확정한다
        for order in [order for order in self.inflight if order["uncertain"]]:
            code, side = order["sCode"], order["nOrderType"]
            if side in (3, 4):
                self.inflight.remove(order)  # 원주문이 남아 있다면 아래에서 다시 취소할 수 있게 된다
                continue
            matches = [no for no, info in server.items() if info[:4] == (side, code, order["nPrice"], order["nQty"])
                       and no not in self.twChejanStocks.rows and no not in self.orderTags]
            if matches:
                self._orderOk(order, matches[0])
            elif isFilled(code, side):
                self.inflight.remove(order)
                strategy.orderAccept(code, side)
                self._resetUnknownBuy()
                self.log("주문확인", "{0} {1} 주문이 체결된 것을 확인하였습니다.".format(order["sRQName"], SIDE_NAME[side]), "order")
            elif self.doubt is None:  # 잔고를 믿을 수 없는 동안에는 결과를 정하지 않는다
                self._orderFail(order, KiwoomError("서버에 접수되지 않았습니다."))

        # 2. 미체결 목록
        for no, row in list(self.twChejanStocks.rows.items()):
            if no not in server:
                if isFilled(row["stockCode"], 1 if row["hogaGb"] == "+매수" else 2):
                    self.twChejanStocks.delRows(no)
                    self.closed[no] = row["chejanCount"]
                    self.cancelCheck.pop(no, None)
                    self._resetUnknownBuy()
                elif self.doubt is None:
                    # 이 프로그램이 신청한 매수주문이 체결도 취소도 확인되지 않고 없어졌다
                    if row["hogaGb"] == "+매수" and row["screenNo"] and not row["isCancel"] and row["chejanCount"] == 0:
                        self.unknownBuy += 1
                        if self.unknownBuy == self.UNKNOWN_COUNT:
                            self.log("잔고확인", self.buyBlock, "error")
                    self._cancelOrder(no)
        for no, (side, code, price, count, filled) in server.items():
            row = self.twChejanStocks.rows.get(no)
            if row is None:
                self.closed.pop(no, None)
                self._addOrder(no, side, code, price, count, filled)
            else:
                row.update({"chejanCount": filled, "missCount": count - filled, "orderStatus": "체결" if filled else "접수"})
                if row["isCancel"] and no not in self.cancelCheck:
                    row["isCancel"] = False

        # 3. 보유종목
        for code in [code for code in self.twMyStocks.rows if code not in held]:
            self._removeStock(code)
        for code in [code for code in self.appSettings.myStrategy if code not in held]:
            del self.appSettings.myStrategy[code]
        for code, (averagePrice, nowPrice, count) in held.items():
            self.setStock(code, averagePrice, nowPrice, count)
        self.balance.clear()

        # 4. 이미 끝난 매수의 잠금을 해제한다
        buying = {row["stockCode"] for row in self.twChejanStocks.rows.values() if row["hogaGb"] == "+매수"}
        buying |= {code for code, side in strategy.orderQueue if side == 1}
        strategy.newBuying.intersection_update(buying - set(held))
        for code in [code for code in strategy.addBuyBase if code not in buying]:
            del strategy.addBuyBase[code]

        # 5. 서버의 주문가능금액은 진행중인 매수주문 금액이 빠진 값이고, 전략에서 다시 빼므로 더해 둔다
        self.cash = cash + strategy.getBuyingAmount()
        if profit is not None:
            self.todayProfit = profit

        if not self.ready:
            self.ready = True
            self._onStatus("{0} 서버에 연결되었습니다. 잔고 조회를 마쳤습니다.".format(self.client.modeName))
        self.realEvent.set()
        self.save()

    # ------------------------------------------------------------------ 실시간 등록과 종목명 조회
    async def _realLoop(self):
        while True:
            await self.realEvent.wait()
            self.realEvent.clear()
            if not self.subscribed:
                continue
            try:
                await self._updateReal()
            except (KiwoomError, UncertainError) as e:
                self.log("실시간 등록", "실패하여 다시 시도합니다: {0}".format(e), "error")
                self.realEvent.set()
                await asyncio.sleep(3)
            except Exception:
                self.logError("실시간 등록")
                self.realEvent.set()
                await asyncio.sleep(10)

    async def _updateReal(self):
        codes = list(self.twMyStocks.rows) + [row["stockCode"] for row in self.twChejanStocks.rows.values()] + list(self.conStocks)
        codes, registered = list(dict.fromkeys(codes)), self.registered
        removes = sorted(registered - set(codes))
        if removes:
            await self.client.call({"trnm": "REMOVE", "grp_no": "1", "refresh": "1", "data": [{"item": removes, "type": ["0B"]}]})
            registered.difference_update(removes)
        adds = [code for code in codes if code not in registered]
        for idx in range(0, len(adds), 50):
            await self.client.call({"trnm": "REG", "grp_no": "1", "refresh": "1", "data": [{"item": adds[idx:idx + 50], "type": ["0B"]}]})
            registered.update(adds[idx:idx + 50])

        names = [code for code in codes if code not in self.basePrice]
        for idx in range(0, len(names), 50):
            rows = await self.client.requestList("ka10095", {"stk_cd": "|".join(names[idx:idx + 50])}, "atn_stk_infr")
            for row in rows:
                code = stockCode(row.get("stk_cd"))
                self.setName(code, row.get("stk_nm"))
                self.basePrice[code] = abs(toInt(row.get("base_pric")))
                if code in self.conStocks and self.conStocks[code]["nowPrice"] == 0:
                    self.conStocks[code].update({"nowPrice": abs(toInt(row.get("cur_prc"))), "changeRate": toFloat(row.get("flu_rt"))})

    # ------------------------------------------------------------------ 정기 처리
    async def _timerLoop(self):
        while True:
            await asyncio.sleep(0.5)
            try:
                self._timer()
            except Exception:
                self.logError("정기처리")
                await asyncio.sleep(5)

    def _timer(self):
        now = time.monotonic()
        if self.today != self._date():  # 날짜가 바뀌면 재매수금지 목록을 비운다(주문번호도 매일 새로 시작한다)
            self.today = self._date()
            self.appSettings.orderList.clear()
            self.orderTags.clear()
            self.closed.clear()
            self.cancelCheck.clear()
            self.basePrice.clear()
            self._clearWatch()  # 어제의 감시종목과 체결강도를 오늘 매수에 사용하지 않는다
            self.todayProfit = 0
            self.requestSync()
            self.save()

        if self.myStrategy.isRun and self.ready and (self.watchTask is None or self.watchTask.done()) \
                and (self.watchDate != self.today or self.watchEarly) and self._clock() >= self._watchTime():
            self._startWatch()

        # 미체결 대기시간을 초과한 주문 취소(이 프로그램에서 신청한 주문만)
        if self.ready and self.appSettings.vOrderCancelSecActive:
            for row in self.twChejanStocks.getRowDatas():
                if row["screenNo"] and not row["isCancel"] and now - row["recvTime"] > self.appSettings.vOrderCancelSec:
                    self.myStrategy.orderCancel(row)

        # 취소가 확인되지 않거나 잔고 이벤트와 보유수량이 다르면 서버에서 다시 조회한다
        for no in [no for no, limit in self.cancelCheck.items() if now > limit]:
            del self.cancelCheck[no]
            self.requestSync()
        for code in [code for code, info in self.balance.items() if now > info[2]]:
            del self.balance[code]
            self.requestSync()
        if self.doubt is not None and now > self.doubt["retry"]:
            self.doubt["retry"] = math.inf  # 조회가 끝나면 다음 시각을 새로 정한다
            self.requestSync()

        self._writeLog()
        if now - self.saveTime > self.SAVE_SEC:
            self.save()

    # ------------------------------------------------------------------ 화면에 표시할 상태
    # 해당 순수익율이 되는 가격(수수료 절삭과 호가단위 때문에 실제 주문가격과 조금 다를 수 있다)
    def _priceAt(self, averagePrice, rate):
        return averagePrice * (1 + self.buyTaxRate) * (1 + rate / 100) / (1 - self.sellTaxRate - self.taxRate)

    # 계좌 목록에 표시할 요약
    def getSummary(self):
        rows = self.twMyStocks.rows.values()
        buyAmount, nowAmount = sum(row["buyAmount"] for row in rows), sum(row["nowAmount"] for row in rows)
        return {
            "id"        : self.accountId,
            "name"      : self.name,
            "condition" : self.conditionName,
            "status"    : {"connected": self.connected, "ready": self.ready, "isRun": self.myStrategy.isRun, "isBlocked": self.buyBlock != "",
                           "message": self._runMessage() if self.ready and (self.myStrategy.isRun or self.buyBlock) else self.statusMessage},
            "account"   : {
                "cash": self.cash, "orderable": max(0, int(self.getAccountInfo()["vOrderableAmount"] - self.myStrategy.getBuyingAmount())),
                "buyAmount": buyAmount, "nowAmount": nowAmount, "profit": nowAmount - buyAmount,
                "profitRate": (nowAmount - buyAmount) / buyAmount * 100 if buyAmount else 0, "todayProfit": int(self.todayProfit),
                "slotUsed": len(self.myStrategy.getTradeStocks()), "slotMax": self.appSettings.vTradeMaxCount,
                "capitalLimit": self.appSettings.vCapitalLimit,
            },
        }

    def _runMessage(self):
        if self.buyBlock:
            return self.buyBlock
        if self.watchMessage:
            return self.watchMessage
        if self.watchDate != self.today:
            clock = self._watchTime()
            return "{0}:{1}에 감시할 종목을 새로 찾습니다. 보유종목은 계속 확인합니다.".format(clock[:2], clock[2:])
        return "'{0}' {1} 자동매매 실행중 · 감시 {2}종목".format(self.conditionName, "조건으로" if self.autoMode is None else "방식으로", len(self.conStocks))

    def getState(self):
        s, isTrailing = self.appSettings, self.appSettings.currentTab == 0
        stocks = []
        for row in self.twMyStocks.getRowDatas():
            state = s.myStrategy.get(row["stockCode"], {})
            addCount = state.get("tsAddBuy" if isTrailing else "slAddBuy", 0)
            isActive = isTrailing and (state.get("tsActive", False) or addCount > 0)
            sellRate = InfiniteStrategy.MIN_PROFIT_RATE if isActive else (s.vtsTargetProfit if isTrailing else s.vslTargetProfit)
            isAddBuy = s.vtsTouchDivideBuyActive if isTrailing else s.vslTouchDivideBuyActive
            sellPrice = self._priceAt(row["averagePrice"] + 1, sellRate)
            buyPrice = self._priceAt(row["averagePrice"], s.vtsTargetLoss if isTrailing else s.vslTargetLoss)
            stocks.append({
                **row, "addCount": addCount,
                "sellPrice": math.ceil(sellPrice / priceTick(sellPrice)) * priceTick(sellPrice),
                "addBuyPrice": int(buyPrice / priceTick(buyPrice)) * priceTick(buyPrice) if isAddBuy else 0,
            })

        orders = [{**row, "title": SCREEN_NAME.get(row["screenNo"], "직접주문")} for row in self.twChejanStocks.getRowDatas()]
        for row in orders:
            del row["recvTime"]
        cons = []
        for code, row in reversed(self.conStocks.items()):
            moment = self.myStrategy.conStrategy.get(code, {})
            cons.append({**row, "stockName": self.stockNames.get(code, ""), "momentCount": len(moment.get("momentList", [])),
                         "momentStrength": moment.get("momentStrength", 0), "momentSell": moment.get("momentSell", 0)})

        return {
            **self.getSummary(),
            "customName": self.customName,
            "conditions": self._watchModes(),
            "stocks"    : stocks,
            "orders"    : orders,
            "conStocks" : cons,
            "banList"   : [{"stockCode": code, "stockName": name} for code, name in sorted(s.orderList, key=lambda row: row[1])],
            "settings"  : s.toDict(),
            "logs"      : list(self.logs)[-200:],
        }

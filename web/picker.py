"""조건식 없이 감시할 종목을 고른다(키움 종목정보와 일봉 사용)

손절하지 않고 추가매수하는 전략이므로, 오르는 종목이 아니라 깊게 떨어지지 않을 종목을 고르는 것이 목적이다.
고른 종목을 언제 사고파는지는 매매전략(InfiniteStrategy)이 정한다.
"""
import re

from web.kiwoom_rest import INVALID_TOKEN, RATE_LIMIT, KiwoomError
from web.store import JsonFile

AUTO_MODES = {"auto:stock": "자동 선정 · 대형주", "auto:etf": "자동 선정 · 지수 ETF"}
ETF_CODES = ("069500", "102110", "229200")  # KODEX 200, TIGER 200, KODEX 코스닥150
MAX_PICK = 100  # 거래대금이 큰 순서로 감시할 최대 종목 수
RANGE_DAYS = 20
SURGE_DAYS = 60
BAD_STATE = re.compile("관리|환기|거래정지|정리매매|투자유의|투자주의|투자경고|투자위험|단기과열")


def toNumber(value):
    text = str(value or "").replace(",", "").strip().lstrip("+-")
    return float(text) if re.fullmatch(r"\d+(\.\d+)?", text) else 0.0


# 우선주, 스팩, 리츠, 중국 관련주(9로 시작)는 제외한다
def isCommon(row):
    return re.fullmatch(r"[0-8]\d{4}0", row["code"]) is not None and re.search("스팩|리츠", row["name"]) is None \
        and str(row.get("marketCode") or "0").strip() in ("0", "10")


def isNormal(row):
    return str(row.get("auditInfo") or "").strip() in ("", "정상") and str(row.get("orderWarning") or "0").strip() == "0" \
        and BAD_STATE.search(str(row.get("state") or "")) is None


# 어제까지의 일봉 요약: [평균 거래대금(원), 평균 하루 변동폭(%), 60일 상승률(%)]. 거래정지이거나 상장한 지 얼마 안 된 종목은 None
def summarize(rows, today):
    bars = sorted(((str(row.get("dt", "")), *(toNumber(row.get(key)) for key in ("cur_prc", "high_pric", "low_pric", "trde_qty")))
                   for row in rows), reverse=True)
    bars = [bar for bar in bars if bar[0] < today]
    if not bars or bars[0][4] == 0:
        return None
    bars = [bar for bar in bars if min(bar[1:]) > 0]
    if len(bars) <= SURGE_DAYS:
        return None
    recent = bars[:RANGE_DAYS]
    return [sum(close * volume for _, close, _, _, volume in recent) / RANGE_DAYS,
            sum((high - low) / close for _, close, high, low, _ in recent) / RANGE_DAYS * 100,
            (bars[0][1] / bars[SURGE_DAYS][1] - 1) * 100]


class StockPicker:
    def __init__(self, path):
        self.file = JsonFile(path)  # 일봉 요약은 하루에 한 번만 조회한다
        self.date = ""
        self.daily = {}             # {종목코드: 일봉 요약}
        saved = self.file.load()
        if type(saved) is dict and type(saved.get("stocks")) is dict:
            self.date, self.daily = saved.get("date", ""), saved["stocks"]

    # 반환값: ([(종목코드, 종목명)], 고른 과정 안내), 조회하지 못하면 KiwoomError 또는 UncertainError
    async def pick(self, client, mode, settings, today, onProgress=lambda done, total: None):
        etfs = await self._list(client, "8")
        if mode == "auto:etf":
            return self._pickEtf(etfs, settings)

        stocks = {**await self._list(client, "0"), **await self._list(client, "10")}
        if not stocks:
            raise KiwoomError("종목 목록이 비어 있습니다.")
        steps = ["전체 {0:,}".format(len(stocks))]

        def keep(title, check):
            for code in [code for code, row in stocks.items() if not check(code, row)]:
                del stocks[code]
            steps.append("{0} {1:,}".format(title, len(stocks)))

        keep("보통주", lambda code, row: code not in etfs and isCommon(row))
        keep("시가총액", lambda code, row: toNumber(row.get("listCount")) * toNumber(row.get("lastPrice")) >= settings.vPickMarketCap * 1e12)
        keep("위험종목 제외", lambda code, row: isNormal(row))
        keep("주가", lambda code, row: 0 < toNumber(row.get("lastPrice")) <= settings.vPickMaxPrice)

        await self._loadDaily(client, list(stocks), today, onProgress)
        keep("거래대금", lambda code, row: self.daily.get(code) and self.daily[code][0] >= settings.vPickAmount * 1e8)
        keep("하루 변동폭", lambda code, row: self.daily[code][1] <= settings.vPickRange)
        keep("급등 제외", lambda code, row: self.daily[code][2] < settings.vPickSurge)

        codes = sorted(stocks, key=lambda code: -self.daily[code][0])[:MAX_PICK]
        picked = [(code, stocks[code]["name"]) for code in codes]
        if not picked:
            return [], " → ".join(steps) + ". 기준에 맞는 종목이 없습니다. 설정에서 자동 선정 기준을 바꿔 주세요."
        return picked, "{0}. 감시할 종목 {1}개: {2}".format(" → ".join(steps), len(picked), ", ".join(name for _, name in picked))

    def _pickEtf(self, etfs, settings):
        picked = [(code, etfs[code]["name"]) for code in ETF_CODES if code in etfs and isNormal(etfs[code])]
        if not picked:
            raise KiwoomError("지수 ETF를 종목 목록에서 찾을 수 없습니다.")
        message = "감시할 ETF {0}개: {1}".format(len(picked), ", ".join(name for _, name in picked))
        for code, name in picked:
            price = toNumber(etfs[code].get("lastPrice"))
            if not settings.vBuyRate and price > settings.vBuyAmountValue:
                message += "\n{0}은(는) 1주가 {1:,.0f}원이라 신규매수 금액({2:,}원)으로 살 수 없습니다.".format(name, price, settings.vBuyAmountValue)
        return picked, message

    # 시장구분 0: 코스피, 10: 코스닥, 8: ETF
    async def _list(self, client, market):
        result = {}
        for row in await client.requestList("ka10099", {"mrkt_tp": market}, "list"):
            code = str(row.get("code") or "").strip()
            if len(code) == 6:
                result[code] = {**row, "code": code, "name": str(row.get("name") or "").strip()}
        return result

    async def _loadDaily(self, client, codes, today, onProgress):
        today = today.replace("-", "")
        if self.date != today:
            self.date, self.daily = today, {}
        failed = 0
        try:
            for idx, code in enumerate(codes):
                onProgress(idx, len(codes))
                if code in self.daily:
                    continue
                try:
                    data, _ = await client.request("ka10081", {"stk_cd": code, "base_dt": today, "upd_stkpc_tp": "1"})
                except KiwoomError as e:
                    if e.code in (None, RATE_LIMIT, INVALID_TOKEN):
                        raise  # 종목이 아니라 연결의 문제이므로 나중에 이어서 조회한다
                    failed += 1
                    continue
                self.daily[code] = summarize(data.get("stk_dt_pole_chart_qry") or [], today)
        finally:
            try:
                self.file.save({"date": self.date, "stocks": self.daily})
            except OSError:
                pass  # 다음에 다시 조회하면 된다
        if failed * 2 > len(codes):
            raise KiwoomError("일봉을 조회하지 못한 종목이 많습니다({0}/{1}).".format(failed, len(codes)))

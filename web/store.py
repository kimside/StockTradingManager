"""매매 상태 저장소: 화면(PyQt) 없이 전략(InfiniteStrategy)이 쓰던 표와 설정을 그대로 제공한다"""
import json
import os
import re


class Table:
    """QTableWidgetMyStocks에서 전략이 사용하는 함수만 같은 이름으로 제공하는 메모리 표"""

    def __init__(self, key, columns):
        self.key = key
        self.columns = columns  # {컬럼ID: 자료형}
        self.rows = {}

    def _convert(self, colType, value):
        if value is None or (value == "" and colType in (int, float)):
            return colType()
        if colType is bool:
            return value if type(value) is bool else str(value).lower() == "true"
        if colType in (int, float) and type(value) is str:
            value = value.replace(",", "")
        return colType(float(value)) if colType is int else colType(value)

    def isExist(self, key):
        return key if key in self.rows else None

    # 전달받은 컬럼만 갱신한다(없는 행은 기본값으로 추가)
    def addRows(self, datas):
        for data in datas if type(datas) is list else [datas]:
            row = self.rows.setdefault(data[self.key], {colId: colType() for colId, colType in self.columns.items()})
            for colId, colType in self.columns.items():
                if colId in data:
                    row[colId] = self._convert(colType, data[colId])

    # 복사본을 전달하므로, 변경한 내용은 addRows로 다시 넣어야 반영된다
    def getRowDatas(self, key=None):
        if key is not None:
            return [dict(self.rows[key])] if key in self.rows else []
        return [dict(row) for row in self.rows.values()]

    def getColumnDatas(self, colId):
        return [row[colId] for row in self.rows.values()]

    def delRows(self, keys):
        for key in keys if type(keys) is list else [keys]:
            self.rows.pop(key, None)


class HHMM(str):
    """전략이 사용하는 QTime.toString("hhmm")과 같은 형태를 제공하는 시각"""

    def toString(self, _format="hhmm"):
        return str(self)


# 설정ID: (기본값, 최솟값, 최댓값). 기본값은 자본금 120만원, 1종목 기준이다
SETTING_SPEC = {
    "vRunStartTime"          : ("0900", None, None),
    "vRunEndTime"            : ("1515", None, None),
    "vCapitalLimit"          : (1200000, 0, 9999999999),  # 이 프로그램이 사용할 최대 금액(0: 제한없음)
    "vTradeMaxCount"         : (1, 1, 99),
    "vBuyRate"               : (False, None, None),       # True: 비율지정, False: 금액지정
    "vBuyRateValue"          : (4, 1, 100),
    "vBuyAmountValue"        : (50000, 1000, 999999999),
    "vOrderCancelSecActive"  : (True, None, None),
    "vOrderCancelSec"        : (10, 3, 3600),
    "currentTab"             : (0, 0, 1),                 # 0: TrailingStop, 1: StopLoss
    "vtsTargetProfit"        : (1.5, 1.5, 100.0),
    "vtsTargetLoss"          : (-10.0, -50.0, -1.0),
    "vtsTouchDivideBuyActive": (True, None, None),
    "vtsTouchDivideRate"     : (30.0, 1.0, 100.0),
    "vtsTouchDivideServeRate": (50.0, 0.0, 100.0),
    "vslTargetProfit"        : (1.5, 1.5, 100.0),
    "vslTargetLoss"          : (-10.0, -50.0, -1.0),
    "vslTouchDivideBuyActive": (True, None, None),
    # 자동 선정 기준(web/picker.py)
    "vPickMarketCap"         : (1.0, 0.1, 1000.0),        # 시가총액 최소(조원)
    "vPickAmount"            : (50.0, 1.0, 100000.0),     # 최근 20일 평균 거래대금 최소(억원)
    "vPickMaxPrice"          : (50000, 1000, 99999999),   # 주가 최대(원)
    "vPickRange"             : (4.0, 0.5, 30.0),          # 최근 20일 평균 하루 변동폭 최대(%)
    "vPickSurge"             : (30.0, 1.0, 1000.0),       # 최근 60일 상승률 제한(%)
}


class AppSettings:
    """전략이 읽는 설정값과 매매상태(재매수금지 목록, 전략상태)"""

    # 설정 화면에는 있었지만 전략에서 사용하지 않는 값
    vtsTouchDivideBuy = 0
    vtsTouchDivideProfit = 0.0
    vslTouchDivideBuy = 0

    def __init__(self):
        self.orderList = set()  # 당일 재매수금지 목록: (종목코드, 종목명)
        self.myStrategy = {}    # 보유종목 전략상태
        self.apply({key: spec[0] for key, spec in SETTING_SPEC.items()})

    # 입력값을 검사하고 자료형을 맞춘다. 잘못된 값이 있으면 ValueError가 발생하고 아무것도 바꾸지 않는다
    @staticmethod
    def validate(values):
        result = {}
        for key, value in values.items():
            if key not in SETTING_SPEC:
                raise ValueError("알 수 없는 설정입니다: {0}".format(key))

            default, minValue, maxValue = SETTING_SPEC[key]
            if type(default) is bool:
                if type(value) is not bool:
                    raise ValueError("{0}: 예/아니오 값이 필요합니다.".format(key))
            elif type(default) is str:
                if not re.fullmatch(r"([01]\d|2[0-3])[0-5]\d", str(value)):
                    raise ValueError("{0}: 시각은 0900처럼 4자리로 입력하세요.".format(key))
                value = HHMM(value)
            else:
                try:
                    value = type(default)(float(value))
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("{0}: 숫자가 필요합니다.".format(key)) from None
                if not minValue <= value <= maxValue:
                    raise ValueError("{0}: {1} ~ {2} 사이로 입력하세요.".format(key, minValue, maxValue))
            result[key] = value
        return result

    def apply(self, values):
        for key, value in self.validate(values).items():
            setattr(self, key, value)

    def toDict(self):
        return {key: getattr(self, key) for key in SETTING_SPEC}


class JsonFile:
    """내용이 바뀐 경우에만 임시파일에 쓴 뒤 교체한다(저장 중에 종료되어도 기존 파일이 깨지지 않는다)"""

    def __init__(self, path):
        self.path = path
        self.saved = None

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fileData:
                return json.load(fileData)
        except FileNotFoundError:
            return {}
        except ValueError:
            os.replace(self.path, self.path + ".broken")
            return {}

    def save(self, data):
        text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True)
        if text != self.saved:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path + ".tmp", "w", encoding="utf-8") as fileData:
                fileData.write(text)
            os.replace(self.path + ".tmp", self.path)
            self.saved = text

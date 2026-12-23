import datetime, time;

from PyQt5 import QtCore;
from modules.strategy.AbstractStrategy import AbstractStrategy;

#1. 조건검색으로 검색된 항목을 이탈시키지 않고.. 계속 모니터링하면서..
#   내부적 로직의 특정 조건에 만족되면.. 매수신청
#2. 손익율이 -10%되면.. 지정금액 or 비율로 추가매수 실행
#3. 시장의 상황에 따라 실행하는 조건식을 선택(매수/투자비율 조정? 현금확보?)

class InfiniteStrategy(AbstractStrategy):
    #손절없음: 매수/매도 수수료와 세금을 제한 순수익율이 이 값(%)보다 낮으면 매도하지 않는다
    MIN_PROFIT_RATE = 1.5;
    #서버에서 거부된 주문을 다시 신청하기까지 대기시간(초)
    REJECT_WAIT_SEC = 30;

    def __init__(self, parent=None):
        self.isRun = False;
        self.parent = parent;
        self.appSettings = self.parent.appSettings;
        self.myStrategy  = self.appSettings.myStrategy;
        self.monentSize  = 150;
        self.datetime    = datetime.datetime;
        
        self.startTime     = self.appSettings.vRunStartTime.toString("hhmm"); #자동매매 시작시간
        self.endTime       = self.appSettings.vRunEndTime.toString("hhmm");   #자동매매 종료시간
        self.tradeMaxCount = self.appSettings.vTradeMaxCount;                 #자동매매 거래 종목 갯수 제한
        self.buyRateActive = self.appSettings.vBuyRate;                       #매수 비율/금액지정 여부(True: 비율, False:금액지정)
        self.buyRate       = self.appSettings.vBuyRateValue;                  #매수 매수가능금액 대비 지정비율
        self.buyAmount     = self.appSettings.vBuyAmountValue;                #매수 지정금액
        self.currentTab    = self.appSettings.currentTab;                     #TrailingStop/StopLoss 활성화 탭(0:TrailingStop, 1:StopLoss)

        self.tsProfitRate    = self.appSettings.vtsTargetProfit;         #TrailingStop 목표수익율
        self.tsLossRate      = self.appSettings.vtsTargetLoss;           #TrailingStop 목표손실율
        self.tsDivBuyActive  = self.appSettings.vtsTouchDivideBuyActive; #TrailingStop 추가매수 활성화 여부
        self.tsDivBuyCount   = self.appSettings.vtsTouchDivideBuy;       #TrailingStop 추가매수 횟수
        self.tsDivProfitRate = self.appSettings.vtsTouchDivideProfit;    #TrailingStop 목표수익율 달성 후 분할매도 추가수익율
        self.tsDivRate       = self.appSettings.vtsTouchDivideRate;      #TrailingStop 목표수익율 달성 후 분할매도 비율
        self.tsServeRate     = self.appSettings.vtsTouchDivideServeRate; #TrailingStop 목표수익율 달성 후 보존수익율
        
        self.slProfit       = self.appSettings.vslTargetProfit;          #StopLoss 목표수익율
        self.slLossRate     = self.appSettings.vslTargetLoss;            #StopLoss 목표손실율
        self.slDivBuyActive = self.appSettings.vslTouchDivideBuyActive;  #StopLoss 추가매수 활성화 여부
        self.slDivBuyCount  = self.appSettings.vslTouchDivideBuy;        #StopLoss 추가매수 횟수

        #조건검색 결과 전략분석
        self.conStrategy = {};
        
        #매수/매도 요청 목록
        #(매수/매도 주문시 서버로 부터 응답을 받기 전에 실시간 처리로직으로 부터 주문이 중복으로 처리될 경우가 있어,
        # 접수데이터 수신이전에는 주문신청은 내부적으로 별도 관리를 해야한다, 접수데이터 수신시 해당 데이터는 삭제처리...)
        self.orderQueue = set([]);
        self.orderInfo  = {};      #접수대기 주문내용(거부시 원복용)   key: (종목코드, 주문유형)
        self.rejectWait = {};      #거부된 주문의 재신청 가능시각       key: (종목코드, 주문유형)
        self.addBuyBase = {};      #추가매수 신청시점의 보유수량(체결 후 잔고가 반영되기 전 중복 추가매수 방지)
        self.lackNotice = set([]); #추가매수 자금부족 안내를 출력한 종목
        self.newBuying  = set([]); #신규매수를 신청하고 아직 잔고에 반영되지 않은 종목
        self.newBuyWait = 0;       #신규매수가 거부된 경우 다음 신규매수 가능시각(여러 종목의 주문이 연달아 거부되는 것을 방지)
    
    #매수전략
    def buyStrategy(self, obj):
        dt          = self.datetime.now();
        hhmm        = "{0:02d}{1:02d}".format(dt.hour, dt.minute);
        isTradeTime = (hhmm >= self.startTime and hhmm <= self.endTime);
        
        if self.isRun and isTradeTime:
            if obj["f9001"] in self.conStrategy:
                thisStrategy = self.conStrategy[obj["f9001"]];
            
                #재매수금지 대상에 포함되지 않음(종목명 표기는 조회방법에 따라 다를 수 있어 종목코드로만 비교한다)
                #계좌보유주식 목록에 없음
                #매수 진행중이 아님(취소를 신청한 주문도 취소가 확인되기 전까지는 체결될 수 있다)
                #순간체결강도 집계 목록이 50개 넘음
                #순간체결강도가 150이상
                #매도비율이 30%보다 낮다면
                #종목코드가 9로 시작하지 않음(중국관련주식 제외)
                #보유종목과 매수 진행중인 종목의 갯수가 매수최대갯수보다 적음
                #직전 신규매수가 거부되었다면 대기시간이 지났음
                if not obj["f9001"] in [stockCode for (stockCode, stockName) in self.appSettings.orderList] \
                    and self.parent.twMyStocks.isExist(obj["f9001"]) == None     \
                    and len(thisStrategy["momentList"]) > 50                     \
                    and thisStrategy.get("momentStrength", 0)  > 150             \
                    and thisStrategy.get("momentSell", 0) < 30                   \
                    and obj["f9001"].find("9") != 0                              \
                    and not self.isBuying(obj["f9001"])                          \
                    and len(self.getTradeStocks()) < self.tradeMaxCount          \
                    and time.time() >= self.newBuyWait:
                    
                    order = self.getBuyCount({
                        "sScrNo"    : "3001",
                        "nOrderType": 1,
                        "sCode"     : obj["f9001"],
                        "sCount"    : 0,
                        "nQty"      : 0,
                        "nPrice"    : obj["f10"  ],
                        "reason"    : "조건검색 신규 매수"
                    });

                    if order["nQty"] > 0:
                        #체결,잔고 signal받는 곳에서 처리할려고 했는데.. 그사이 너무 많이 매수 신청을 해서.. 신청즉시 재매수금지 등록을 해야함
                        #근데... 신청결과에서는 잔고부족이나, 기타 다른 오류는 확인이 불가한데... 이거 신청만 되고 체결이 안되면..
                        #그냥 재매수 금지항목에만 등록되는건데. 뭐 다른 방법이 없나???
                        self.appSettings.orderList.add((obj["f9001"], obj["f302"]));
                        self.newBuying.add(obj["f9001"]);
                        result = self.sendOrder(order, {
                            "stockCode" : obj["f9001"],
                            "stockName" : obj["f302" ],
                        });

                        if result != 0:#모의서버 매수금지 항목이거나 기타 확인 과정의 오류가 발생한다고 해도.. 0값이 넘어오는데.. 이건 어쩌나?
                            self.appSettings.orderList.remove((obj["f9001"], obj["f302"]));
                            self.newBuying.discard(obj["f9001"]);
                    else:
                        result = -1;
            else:
                self.conStrategy[obj["stockCode"]] = {
                    "momentList"    : [],
                    "momentStrength": 0,
                    "momentSell"    : 0,
                };
    #매도전략
    def sellStrategy(self, obj):
        dt          = self.datetime.now();
        hhmm        = "{0:02d}{1:02d}".format(dt.hour, dt.minute);
        isTradeTime = (hhmm >= self.startTime and hhmm <= self.endTime);

        if self.isRun and isTradeTime:
            myStocks = self.parent.twMyStocks.getRowDatas(obj["f9001"]);
            for myStock in myStocks:
                #추가매수가 잔고에 반영되었다면 다음 추가매수를 허용한다
                if myStock["stockCount"] > self.addBuyBase.get(obj["f9001"], myStock["stockCount"]):
                    del(self.addBuyBase[obj["f9001"]]);

                if self.currentTab == 0:
                    self.trailingStop(obj, myStock);
                else:
                    self.stopLoss(obj, myStock);
    
    #주문취소
    def orderCancel(self, chejanStock):
        """
        3001: 신규매수,
        3002: 신규매도,
        3011: TrailingStop(매수) 손실 추가매수,
        3012: TrailingStop(매도) 수익달성,
        3013: TrailingStop(매도) 수익보존,
        3014: TrailingStop(매도) 손실 전량매도,
        3015: TrailingStop(매도) 수익 달성 후 매도비율 높을경우 전량매도,
        3016: TrailingStop(매도) 추가매수 반등 수수료 전량매도,
        3021: StopLoss(매수) 손실 추가매수,
        3022: StopLoss(매도) 수익달성,
        3023: StopLoss(매도) 손실 전량매도,
        3999: 기타주문,
        """
        orderCount = chejanStock["orderCount"] if chejanStock["orderStatus"] == "접수" else chejanStock["missCount"];
        if orderCount > 0:
            chejanStock["isCancel"] = True;
            self.parent.twChejanStocks.addRows(chejanStock);
            
            result = self.sendOrder({
                "nOrderType" : 3 if chejanStock["hogaGb"] == "+매수" else 4,
                "sScrNo"     : chejanStock["screenNo"  ] or "3999", #로그인시 조회한 미체결 주문은 화면번호가 없다
                "sCode"      : chejanStock["stockCode" ], #주문유형 1:신규매수, 2:신규매도 3:매수취소, 4:매도취소, 5:매수정정, 6:매도정정
                "nQty"       : orderCount               , #접수인 상태에서는 주문수량을 취소하고, 체결 상태에서는 미체결 수량을 취소한다.
                "nPrice"     : chejanStock["nowPrice"  ],
                "sOrgOrderNo": chejanStock["orderNo"   ],
                "reason"     : "체결 대기시간초과 취소({0})".format(chejanStock["hogaGb"]),
            }, chejanStock);

            if result == 0:
                if chejanStock["screenNo"] == "3001":
                    self.appSettings.orderList.discard((chejanStock["stockCode"], chejanStock["stockName"]));
            else:
                chejanStock["isCancel"] = False;
                self.parent.twChejanStocks.addRows(chejanStock);
        else:
            result = -1;
        return result;
    
    #미체결 주문내역 조회(twChejanStocks의 key는 주문번호라서 종목코드로 직접 찾아야 한다)
    def getPendingOrders(self, stockCode):
        return [row for row in self.parent.twChejanStocks.getRowDatas() if row["stockCode"] == stockCode];

    #매수최대갯수에 포함되는 종목코드 조회(보유종목 + 매수 진행중인 종목)
    #전량매도되거나 주문이 거부/취소된 종목은 포함되지 않으므로, 그 자리에 바로 다른 종목을 매수할 수 있다
    def getTradeStocks(self):
        stocks = set(self.parent.twMyStocks.getColumnDatas("stockCode")) | self.newBuying;
        stocks.update(row["stockCode"] for row in self.parent.twChejanStocks.getRowDatas() if row["hogaGb"] == "+매수");
        return stocks;

    #매수주문이 진행중인지 확인(접수 전, 미체결, 체결은 되었지만 잔고에 아직 반영되지 않은 상태)
    def isBuying(self, stockCode):
        return (stockCode, 1) in self.orderQueue \
            or stockCode in self.addBuyBase       \
            or stockCode in self.newBuying        \
            or len([row for row in self.getPendingOrders(stockCode) if row["hogaGb"] == "+매수"]) > 0;

    #해당 가격에 매도할 경우 매수/매도 수수료와 세금을 모두 제한 순수익율(%)
    def getNetProfitRate(self, myStock, price, count):
        trade = self.parent.calcStock({**myStock, "nowPrice": price, "stockCount": count, "reminingCount": 0});
        return trade["profit"] / trade["buyAmount"] * 100;

    #최소 순수익율 이상으로 매도할 수 있는 가격인지 확인
    #(잔고의 매입단가는 1원 미만이 버려진 값이라 실제 수익율은 계산보다 낮을 수 있으므로, 매입단가를 1원 높게 잡아서 확인한다)
    def isProfitable(self, myStock, price, count):
        return self.getNetProfitRate({**myStock, "averagePrice": myStock["averagePrice"] + 1}, price, count) >= self.MIN_PROFIT_RATE;

    #수익매도(손절없음: 순수익율이 최소 순수익율보다 낮으면 어떤 경우에도 매도하지 않는다)
    #현재가 지정가 주문이므로 체결가는 주문가격보다 낮아지지 않는다.
    def sellStock(self, myStock, myStrategy, nowPrice, orderCount, sScrNo, countKey, reason):
        if orderCount <= 0 or not self.isProfitable(myStock, nowPrice, orderCount):
            return -1;

        #수익달성시 재매수 금지목록에 추가한다
        self.appSettings.orderList.add((myStock["stockCode"], myStock["stockName"]));
        myStrategy[countKey] = myStrategy.get(countKey, 0) + 1;

        result = self.sendOrder({
            "sScrNo"    : sScrNo,
            "nOrderType": 2,
            "sCode"     : myStock["stockCode"],
            "nQty"      : orderCount,
            "nPrice"    : nowPrice,
            "reason"    : reason,
        }, myStock);

        if result != 0:
            myStrategy[countKey] -= 1;
        return result;

    #전량 수익매도(현재가로 체결될 수 없는 매도주문과 추가매수 주문은 먼저 취소하고, 취소가 끝난 이후의 틱에서 매도한다)
    def sellAllStock(self, myStock, myStrategy, nowPrice, sScrNo, countKey, reason):
        if not self.isProfitable(myStock, nowPrice, myStock["stockCount"]):
            return -1;

        isWait = False;
        for chejan in self.getPendingOrders(myStock["stockCode"]):
            if chejan["hogaGb"] == "+매수" or (chejan["hogaGb"] == "-매도" and chejan["orderPrice"] > nowPrice):
                isWait = True;
                if not chejan["isCancel"]:
                    self.orderCancel(chejan);

        if isWait:
            return -1;
        return self.sellStock(myStock, myStrategy, nowPrice, myStock["reminingCount"], sScrNo, countKey, reason);

    #추가매수(마틴게일: 보유수량의 2배를 추가매수, 횟수제한 없음, 매수가능금액이 부족하면 가능한 만큼만 매수)
    def addBuyStock(self, myStock, myStrategy, nowPrice, sScrNo, countKey, reason):
        stockCode = myStock["stockCode"];
        if self.isBuying(stockCode):
            return -1;

        order = self.getBuyCount({
            "sScrNo"     : sScrNo,
            "nOrderType" : 1,
            "sCode"      : stockCode,
            "sCount"     : myStock["stockCount"],
            "nQty"       : 0,
            "nPrice"     : nowPrice,
            "reason"     : "{0}({1})".format(reason, myStrategy[countKey]),
        });

        if order["nQty"] <= 0:
            #매수가능금액이 없다면 매도하지 않고 보유한다(반등시 최소 순수익율에서 매도할 수 있도록 추가매수 이력만 남긴다)
            myStrategy[countKey] = max(1, myStrategy[countKey]);
            if not stockCode in self.lackNotice:
                self.lackNotice.add(stockCode);
                self.parent.addConsoleSlot({
                    "sRQName": "추가매수 자금부족",
                    "sScrNo" : sScrNo,
                    "sMsg"   : "{0}({1}) 매수가능금액이 부족하여 추가매수를 할 수 없습니다. 매도하지 않고 보유합니다.".format(myStock["stockName"], stockCode),
                });
            return -1;

        myStrategy[countKey] += 1;
        self.addBuyBase[stockCode] = myStock["stockCount"];
        result = self.sendOrder(order, myStock);

        if result != 0:
            myStrategy[countKey] -= 1;
            self.addBuyBase.pop(stockCode, None);
        else:
            #평단가가 바뀌므로 목표수익율 달성여부를 처음부터 다시 판단한다
            myStrategy["tsActive" ] = False;
            myStrategy["tsDivSell"] = 0;
            self.lackNotice.discard(stockCode);
        return result;

    #트레일링 스탑
    def trailingStop(self, obj, myStock):
        myStrategy  = self.myStrategy.get(obj["f9001"], None);
        conStrategy = self.conStrategy[obj["f9001"]];

        if myStrategy == None:
            return -1;

        nowPrice   = int(obj["f10"]);#현재가
        momentSell = conStrategy.get("momentSell", 0);
        profitRate = self.getNetProfitRate(myStock, nowPrice, myStock["stockCount"]);

        #손실구간: 손절하지 않는다. 순손익율이 목표손실율 이하이고 거래횟수가 100회이상, 매도비율이 30%미만이라면 추가매수
        if self.tsLossRate < 0 and profitRate <= self.tsLossRate:
            if self.tsDivBuyActive and len(conStrategy["momentList"]) > 100 and momentSell < 30:
                return self.addBuyStock(myStock, myStrategy, nowPrice, "3011", "tsAddBuy", "TrailingStop 추가매수");
            return -1;

        #매도는 매도비율이 63%를 초과할 경우에만 진행한다
        if momentSell <= 63:
            return -1;

        if myStrategy["tsActive"]:
            if myStrategy["tsDivSell"] < 1:
                #목표수익율 달성시 최초 분할매도
                orderCount = int(myStock["reminingCount"] * self.tsDivRate / 100);
                orderCount = myStock["reminingCount"] if orderCount == 0 else orderCount;
                return self.sellStock(myStock, myStrategy, nowPrice, orderCount, "3012", "tsDivSell",
                                      "TrailingStop 목표가 달성매도 momentSell:({0})".format(momentSell));

            elif profitRate < self.tsProfitRate * self.tsServeRate / 100:
                #분할매도 이후 수익율이 보존수익율(목표수익율 * 보존비율)보다 낮아졌다면 전량매도
                return self.sellAllStock(myStock, myStrategy, nowPrice, "3013", "tsDivSell",
                                         "TrailingStop 수익보존 매도 momentSell:({0})".format(momentSell));

            else:
                #분할매도 이후 매도비율 63% 초과시 전량매도
                return self.sellAllStock(myStock, myStrategy, nowPrice, "3015", "tsDivSell",
                                         "TrailingStop 현재 매도비율 {0}% 초과 수익보존 매도".format(momentSell));

        elif myStrategy["tsAddBuy"] != 0:
            #추가매수 이력이 있다면 목표수익율까지 기다리지 않고, 최소 순수익율 이상 반등시 전량매도
            return self.sellAllStock(myStock, myStrategy, nowPrice, "3016", "tsDivSell",
                                     "TrailingStop(매도) 추가매수 반등 전량매도, 현재 매도비율{0}%".format(momentSell));
        return -1;

    #스탑로스 탭(손절하지 않고 목표손실율 도달시 추가매수, 목표수익율 도달시 전량매도)
    def stopLoss(self, obj, myStock):
        myStrategy = self.myStrategy.get(obj["f9001"], None);

        if myStrategy == None:
            return -1;

        nowPrice   = int(obj["f10"]);#현재가
        profitRate = self.getNetProfitRate(myStock, nowPrice, myStock["stockCount"]);

        if profitRate >= self.slProfit:
            return self.sellAllStock(myStock, myStrategy, nowPrice, "3022", "slDivSell", "StopLoss 수익달성 매도");

        elif self.slDivBuyActive and self.slLossRate < 0 and profitRate <= self.slLossRate:
            return self.addBuyStock(myStock, myStrategy, nowPrice, "3021", "slAddBuy", "StopLoss 추가매수");
        return -1;

    #계좌 보유주식 일괄매도(계좌 수익/손실 종료, 당일청산 옵션에서만 사용하며 손익과 관계없이 전부 매도한다)
    def stockSellAll(self):
        for myStock in self.parent.twMyStocks.getRowDatas():
            if myStock["reminingCount"] <= 0:
                continue;

            #초당 주문건수 제한에 걸릴 수 있어 최대 5회까지만 재시도한다
            for _ in range(5):
                result = self.sendOrder({
                    "sScrNo"    : "3002",
                    "nOrderType": 2,
                    "sCode"     : myStock["stockCode"    ],
                    "nQty"      : myStock["reminingCount"],
                    "nPrice"    : myStock["nowPrice"     ],
                    "reason"    : "계좌 보유주식 일괄매도",
                }, myStock);

                if result == 0:
                    break;
                time.sleep(0.25);
            else:
                self.parent.addConsoleSlot({
                    "sRQName": "계좌 보유주식 일괄매도",
                    "sScrNo" : "3002",
                    "sMsg"   : "{0}({1}) 매도주문에 실패하였습니다. 직접 확인이 필요합니다.".format(myStock["stockName"], myStock["stockCode"]),
                });

    #진행중인 매수주문 금액(주문가능금액은 체결될 때 차감되므로, 여러 종목을 동시에 매수하면 보유현금을 초과할 수 있다)
    def getBuyingAmount(self):
        amount = sum(info["nQty"] * info["nPrice"] for key, info in self.orderInfo.items() if key[1] == 1);
        for row in self.parent.twChejanStocks.getRowDatas():
            if row["hogaGb"] == "+매수":
                amount += row["orderPrice"] * (row["orderCount"] if row["orderStatus"] == "접수" else row["missCount"]);
        return int(amount * (1 + self.parent.buyTaxRate));

    #매수가능 수량 조회
    def getBuyCount(self, order):
        myAccountInfo = self.parent.gbMyAccount.getAccountInfo();
        vOrderableAmount = myAccountInfo["vOrderableAmount"] - self.getBuyingAmount(); #주문가능금액(진행중인 매수주문 금액 제외)
        nPrice = int(order["nPrice"]);
        orderAmount = 0;
        
        if order["sScrNo"] != "3001":#추가매수의 경우 보유수량의 2배 수량 매수, 단 금액이 부족하다면.. 금액 한도 내에서 매수
            order["nQty"] = min(order["sCount"] * 2, int(vOrderableAmount / (nPrice * (1 + self.parent.buyTaxRate))));
        else:#신규매수의 경우 추가매수 예비금을 제한 비율로 매수
            #추가매수 예수금 = (평가잔액 + 예수금) * 매수비율%
            addBuyReserveAmount = int((myAccountInfo["vTotalNowAmount"] + vOrderableAmount) * self.buyRate / 100); #추가매수 예비금

            if self.buyRateActive:
                orderAmount = (vOrderableAmount - addBuyReserveAmount) * (self.buyRate / 100);
            else:
                orderAmount = self.buyAmount if (vOrderableAmount - addBuyReserveAmount) > self.buyAmount else (vOrderableAmount - addBuyReserveAmount);
            
            buyAmount = (nPrice + int(nPrice * self.parent.buyTaxRate / 10 * 10));
            order["nQty"] = int(orderAmount / buyAmount) if orderAmount > 0 else 0;
        return order;

    #주문신청
    def sendOrder(self, order, stock):
        #주문수량이 0개 이상
        if order["nQty"] <= 0:
            print("{0} - 주문확인필요: {1}({2}) {3}주, {4},".format(self.datetime.now(), stock["stockName"], stock["stockCode"], order["nQty"], order["reason"]));
            return -1;

        key = (stock["stockCode"], order["nOrderType"]);

        #주문 내역에 존재하지 않는다면 주문 신청
        if key in self.orderQueue:
            print("기존 주문내역 존재하여 해당 주문은 스킵처리합니다.(종목: {0}({1}), 주문내역: {2}, 주문사유: {3})".format(stock["stockName"], stock["stockCode"], order["nOrderType"], order["reason"]));
            return -1;

        #서버에서 거부된 주문을 매 틱마다 다시 신청하지 않는다
        if time.time() < self.rejectWait.get(key, 0):
            return -1;

        params = {
            "sRQName"   : "{0}({1})".format(stock["stockName"], stock["stockCode"]),
            "sAccNo"    : self.parent.gbMyAccount.uValue1.currentData(),
            "sScrNo"    : order["sScrNo"    ],                                              #화면번호
            "nOrderType": order["nOrderType"],                                              #주문유형 1:신규매수, 2:신규매도 3:매수취소, 4:매도취소, 5:매수정정, 6:매도정정
            "sCode"     : order["sCode"     ],                                              #종목코드
            "nQty"      : order["nQty"      ],                                              #주문수량
            "nPrice"    : order["nPrice"    ] if order.get("sHogaGb", "00") == "00" else 0, #주문가격
            "sHogaGb"   : order.get("sHogaGb", "00"),                                       #거래구분(sHogaGb) 00: 지정가, 03: 시장가
            "reason"    : order["reason"    ],                                              #주문사유
        };

        if order["nOrderType"] in [3, 4]:
            #매수취소(3), #매도취소(4)
            #취소항목은 addChejanSlot에서 완료 메세지를 받으면 그때 처리하자....
            params["sOrgOrderNo"] = order["sOrgOrderNo"];#원주문번호
            return self.parent.sendOrder(params);

        #접수데이터를 받기 전까지 중복주문을 막고, 거부될 경우 되돌릴 수 있도록 주문내용을 보관한다
        self.orderQueue.add(key);
        self.orderInfo[key] = {"nQty": int(order["nQty"]), "nPrice": int(order["nPrice"]), "sScrNo": order["sScrNo"]};

        if order["nOrderType"] == 2:
            #chejanSignalSlot처리하려고 했는데.. QTableWidget갱신에 시간이 오래 걸리면 무한 매도 주문이 나가서 서버랑 연결이 끊어짐..
            #매도시.. 주문가능수량 갱신은.. 매도 주문 넣으면서..(취소 주문 넣을때는.. 전략에서 다시 주문가능수량 갱신해야 함)
            stock["reminingCount"] -= int(order["nQty"]);
            self.parent.twMyStocks.addRows(stock);

        result = self.parent.sendOrder(params);

        if result != 0:
            self.orderAccept(*key);
            if order["nOrderType"] == 2:
                stock["reminingCount"] += int(order["nQty"]);
                self.parent.twMyStocks.addRows(stock);
        return result;

    #주문 접수(접수대기 목록에서 삭제), 프로그램에서 신청한 접수대기 주문이었다면 True
    def orderAccept(self, stockCode, nOrderType):
        self.orderQueue.discard((stockCode, nOrderType));
        return self.orderInfo.pop((stockCode, nOrderType), None) != None;

    #주문 거부(서버에서 거부된 주문을 신청 이전 상태로 되돌린다)
    def orderReject(self, stockCode, nOrderType):
        key = (stockCode, nOrderType);

        if nOrderType in [3, 4]:
            #취소가 거부되었다면 원주문이 남아있을 경우 다시 취소할 수 있도록 한다
            self.rejectWait[key] = time.time() + self.REJECT_WAIT_SEC;
            for chejan in self.getPendingOrders(stockCode):
                if chejan["hogaGb"] == ("+매수" if nOrderType == 3 else "-매도"):
                    chejan["isCancel"] = False;
                    self.parent.twChejanStocks.addRows(chejan);
            return;

        #이미 접수된 주문이라면 거부가 아니다
        info = self.orderInfo.get(key, None);
        if info == None:
            return;

        self.orderAccept(stockCode, nOrderType);
        self.rejectWait[key] = time.time() + self.REJECT_WAIT_SEC;

        if nOrderType == 2:
            for myStock in self.parent.twMyStocks.getRowDatas(stockCode):
                myStock["reminingCount"] = min(myStock["stockCount"], myStock["reminingCount"] + info["nQty"]);
                self.parent.twMyStocks.addRows(myStock);
        else:
            self.addBuyBase.pop(stockCode, None);
            self.newBuying.discard(stockCode);
            if info["sScrNo"] == "3001":
                self.newBuyWait = time.time() + self.REJECT_WAIT_SEC;

        countKey = {
            "3011": "tsAddBuy" , "3021": "slAddBuy" ,
            "3012": "tsDivSell", "3013": "tsDivSell", "3015": "tsDivSell", "3016": "tsDivSell",
            "3022": "slDivSell",
        }.get(info["sScrNo"], None);
        if countKey != None and stockCode in self.myStrategy:
            self.myStrategy[stockCode][countKey] = max(0, self.myStrategy[stockCode].get(countKey, 0) - 1);
            
    #데이터 수집 및 분석
    def dataAnalysis(self, obj):
        nowPrice    = int(obj["f10"]);#현재가
        conStrategy = self.conStrategy[obj["f9001"]]           \
                      if obj["f9001"] in self.conStrategy else \
                      None;
        
        #검색조건 결과 전략분석
        if conStrategy != None:
            conStrategy["momentList"].append(int(obj["f15"]));
            conStrategy["momentList"] = conStrategy["momentList"][self.monentSize * -1:];

            buySum  = 1;
            sellSum = 1;
            for cnt in conStrategy["momentList"]:
                if cnt > 0:
                    buySum += cnt;
                else:
                    sellSum += cnt;
            
            conStrategy["momentStrength"] = int(buySum / abs(sellSum if sellSum != 0 else 1) * 100); #최근체결강도 확인
            conStrategy["momentSell"]     = int((abs(sellSum) / (buySum + abs(sellSum))) * 100);     #최근매도비율
        else:
            self.conStrategy[obj["f9001"]] = {
                "momentList"    : [],
                "momentStrength": 0,
                "momentSell"    : 0,
            };
        
        #보유주식 계좌 전략분석
        myStocks = self.parent.twMyStocks.getRowDatas(obj["f9001"]);
        for myStock in myStocks:
            myStrategy = self.myStrategy[myStock["stockCode"]]           \
                         if myStock["stockCode"] in self.myStrategy else \
                         None;

            if myStrategy != None:
                if self.currentTab == 0:
                    if myStrategy["tsActive"] == False:
                        if myStock["profitRate"] >= self.tsProfitRate:
                            myStrategy["tsActive"   ] = True;
                            myStrategy["tsHighPrice"] = nowPrice;
                    else:
                        if myStrategy["tsHighPrice"] < nowPrice:
                            myStrategy["tsHighPrice"] = nowPrice;
                myStrategy["nowPrice"    ] = nowPrice;
                myStrategy["averagePrice"] = myStock["averagePrice"];
            else:
                self.myStrategy[myStock["stockCode"]] = {
                    "stockCode"   : myStock["stockCode"   ],
                    "stockName"   : myStock["stockName"   ],
                    "nowPrice"    : myStock["nowPrice"    ],
                    "averagePrice": myStock["averagePrice"],
                    "tsActive"    : False,
                    "tsHighPrice" : 0,
                    "tsDivSell"   : 0,
                    "tsAddBuy"    : 0,
                    "slAddBuy"    : 0,
                    "slDivSell"   : 0,
                };

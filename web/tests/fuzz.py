"""임의의 시세와 서버 오류를 섞어, 매매규칙과 잔고가 항상 맞는지 확인한다

실행: python -m web.tests.fuzz --seed 1 --seconds 40 --faults all --accounts 3
"""
import argparse
import asyncio
import random
import sys

from web.engine import TradeEngine
from web.tests.helper import Bench, until

FAULTS = {
    "none"   : {"partial": 0.3},
    "order"  : {"partial": 0.5, "reject": 0.1, "lateReject": 0.05, "noFill": 0.5, "cancelReject": 0.2, "duplicate": 0.2, "rateLimit": 0.05},
    "network": {"partial": 0.4, "delay": 0.2, "lateReply": 0.3, "timeoutBefore": 0.08, "timeoutAfter": 0.08, "noFill": 0.3, "drop": 0.0008},
}
FAULTS["all"] = {**FAULTS["order"], **FAULTS["network"], "noFill": 0.5, "partial": 0.5}


# 계좌마다 설정, 시세, 오류가 모두 다르다. 한 프로그램에서 동시에 실행해도 서로 영향을 주지 않아야 한다
async def main(args):
    TradeEngine.SYNC_SEC = 5
    return max(await asyncio.gather(*(runAccount(args, args.seed + idx) for idx in range(args.accounts))))


async def runAccount(args, seed):
    rand = random.Random(seed)
    limit, maxCount = rand.choice((300000, 1200000, 5000000)), rand.choice((2, 4, 8))
    stocks = {str(100000 + idx * 10): ("가상{0:02d}".format(idx), int(10 ** rand.uniform(2.7, 4.9))) for idx in range(24)}
    settings = {
        "vCapitalLimit": limit, "vTradeMaxCount": maxCount, "vBuyAmountValue": rand.choice((30000, 50000)),
        "vOrderCancelSec": 3, "currentTab": seed % 2, "vBuyRate": rand.random() < 0.3,
        "vtsTargetLoss": rand.choice((-10, -4)), "vslTargetLoss": rand.choice((-10, -4)),
    }
    mode = rand.choice(("0", "auto:stock"))
    problems, maxSlots = [], 0
    async with Bench(stocks=stocks, seed=seed, cash=limit * 2, faults=dict(FAULTS[args.faults]), isAuto=True, tickSec=0.005, stepRate=0.004, flip=0.015, bias=0.77,
                     cancelMode=rand.choice(("confirm", "echo", "silent")), settings=settings, isReal=args.real) as b:
        b.engine.myStrategy.REJECT_WAIT_SEC = 1
        b.engine.RETRY_SEC = 1
        await b.engine.start(mode, args.real)
        for second in range(args.seconds * 10):
            await asyncio.sleep(0.1)
            active = set(b.server.holdings) | {o["code"] for o in b.server.orders.values() if o["side"] == 1 and o["left"] > 0}
            maxSlots = max(maxSlots, len(active))
            spent = sum(amount for _, amount in b.server.holdings.values()) + b.server.reserved()
            if spent > limit * 1.001:
                problems.append("자본금 한도 초과 {0:,.0f} > {1:,}".format(spent, limit))
            if second % 50 == 49:
                b.engine.appSettings.orderList.clear()  # 하루에 여러 번 매매하도록 재매수금지를 푼다

        # 시세와 오류를 멈추고, 프로그램의 잔고가 서버와 같아지는지 확인한다
        for task in list(b.server.tasks):
            if task.get_coro().__name__ == "_market":
                task.cancel()
        b.server.faults = {"noFill": 1}
        try:
            await until(lambda: b.engine.ready and not b.engine.inflight and not b.difference() and not b.engine.twChejanStocks.rows, 20)
        except AssertionError:
            problems.append("정리되지 않음: {0}".format(b.difference()))
        strategy = b.engine.myStrategy
        if strategy.newBuying or strategy.addBuyBase or strategy.getTradeStocks() != set(b.server.holdings):
            problems.append("잠금이 남아있음: {0} {1} {2}".format(strategy.newBuying, strategy.addBuyBase, strategy.getTradeStocks()))
        if maxSlots > maxCount:
            problems.append("최대 종목수 초과 {0} > {1}".format(maxSlots, maxCount))
        if b.engine.buyBlock:
            problems.append("매수가 멈춘 채로 끝남: {0}".format(b.engine.buyBlock))
        problems += b.server.violations
        problems += [row["message"] for row in b.engine.logs if "Traceback" in row["message"]]

        buys = [row for row in b.server.trades if row["side"] == 1]
        sells = [row for row in b.server.trades if row["side"] == 2]
        print("{0} seed {1:<3} {2:<7} 한도 {3:>9,} 종목 {4}/{5} 매수체결 {6:>3} 매도체결 {7:>3} 최저순수익 {8} 실현손익 {9:>9,.0f} 취소확인 {10:<7} 선정 {11} 잔고확인 {12}회".format(
            "실패" if problems else "정상", seed, args.faults, limit, maxSlots, maxCount, len(buys), len(sells),
            "{0:.3f}%".format(min(row["net"] for row in sells)) if sells else "-", b.server.profit, b.server.cancelMode, mode,
            sum(row["repeat"] for row in b.engine.logs if row["title"] == "잔고확인" and row["kind"] == "error")))
        for text in list(dict.fromkeys(problems))[:15]:
            print("   -", text)
    return 1 if problems else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--seconds", type=int, default=40)
    parser.add_argument("--accounts", type=int, default=1)
    parser.add_argument("--faults", choices=FAULTS, default="all")
    parser.add_argument("--real", action="store_true", help="실전투자 수수료로 시험(가상 서버만 사용)")
    sys.exit(asyncio.run(main(parser.parse_args())))

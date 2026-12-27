"use strict";

const $ = id => document.getElementById(id);
const won = value => Math.round(value).toLocaleString("ko-KR");
const signed = value => (value > 0 ? "+" : "") + won(value);
const percent = value => (value > 0 ? "+" : "") + value.toFixed(2) + "%";
const tone = value => (value > 0 ? "up" : value < 0 ? "down" : "");

// 서버에서 받은 글자는 항상 텍스트로만 넣는다
function el(tag, className, ...children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.append(...children.filter(child => child !== null));
  return node;
}

function setText(id, text, className) {
  $(id).textContent = text;
  if (className !== undefined) $(id).className = className;
}

let toastTimer;
function toast(message) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 5000);
}

async function post(name, body = {}) {
  let result;
  try {
    const response = await fetch("/api/" + name, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    result = await response.json();
  } catch {
    throw new Error("프로그램에 연결할 수 없습니다. 실행중인지 확인해 주세요.");
  }
  if (result.error) throw new Error(result.error);
}

// 화면에 표시하고 있는 계좌에만 적용한다
async function action(button, name, body) {
  const { id, name: accountName } = state;
  button.disabled = true;
  try {
    await post(name, { ...body, account: id });
  } catch (error) {
    toast(`${accountName}: ${error.message}`);
  }
  button.disabled = false;
  if (state) renderDetail(state);
}

// ---------------------------------------------------------------- 화면 그리기
let all = null;    // 모든 계좌의 요약
let state = null;  // 선택한 계좌의 상세내용
let drawn = {};
let isGuide = false;

// 내용이 바뀐 부분만 다시 그린다(스크롤 위치와 선택 상태 유지)
function changed(name, value) {
  const text = JSON.stringify(value);
  if (drawn[name] === text) return false;
  drawn[name] = text;
  return true;
}

function render(next) {
  all = next;
  const { accounts, detail, notices } = all;
  const running = accounts.filter(row => row.status.isRun).length;

  const [useName, otherName] = all.isReal ? ["실전투자", "모의투자"] : ["모의투자", "실전투자"];
  setText("mode", all.isDemo ? "데모 · 가짜 시세" : all.isReal ? "실전투자 · 실제 돈" : useName, all.isDemo ? "badge demo" : all.isReal ? "badge real" : "badge");
  document.body.classList.toggle("real", all.isReal);
  document.title = (all.isDemo ? "데모" : useName) + " 자동매매";
  $("server").className = "status " + (accounts.length && accounts.every(row => row.status.ready) ? "ok" : "");
  $("server").lastElementChild.textContent = !accounts.length ? "App Key를 기다리고 있습니다."
    : accounts.length === 1 ? "" : `계좌 ${accounts.length}개 중 ${running}개 실행중`;
  $("server").hidden = accounts.length === 1;
  $("openGuide").hidden = all.isDemo || !accounts.length;
  $("stopAll").hidden = accounts.length < 2;
  $("stopAll").disabled = !running;

  $("notices").hidden = !notices.length;
  if (changed("notices", notices)) $("notices").replaceChildren(...notices.map(text => el("li", "", text)));
  $("guide").hidden = accounts.length > 0 && !isGuide;
  $("closeGuide").hidden = !accounts.length;
  for (const node of document.querySelectorAll(".useName")) node.textContent = useName;
  for (const node of document.querySelectorAll(".otherName")) node.textContent = otherName;
  setText("keyTab", all.isReal ? "계좌 App Key 관리" : "모의투자 App Key 관리");
  setText("useDir", all.useDir);
  setText("otherDir", all.otherDir);
  setText("otherAccounts", all.otherAccounts.length ? `보관 중인 ${otherName} 계좌: ${all.otherAccounts.join(", ")}` : `보관 중인 ${otherName} 키가 없습니다.`);

  drawAccounts();
  $("detail").hidden = !detail;
  if (detail) {
    if (!state || state.id !== detail.id) drawn = { notices: drawn.notices };  // 계좌가 바뀌면 모두 다시 그린다
    renderDetail(detail);
  }
  state = detail;
}

// 누르는 순간에 버튼이 사라지지 않도록 계좌 버튼은 한 번만 만들고 내용만 바꾼다
const cards = {};
function drawAccounts() {
  const { accounts, detail } = all;
  $("accounts").hidden = accounts.length < 2;
  for (const id of Object.keys(cards)) {
    if (!accounts.some(row => row.id === id)) {
      cards[id].node.remove();
      delete cards[id];
    }
  }

  accounts.forEach((row, idx) => {
    if (!cards[row.id]) {
      const card = { name: el("b"), state: el("span"), profit: el("strong"), today: el("span"), slot: el("span") };
      card.status = el("span", "status", el("i"), card.state);
      card.node = el("button", "account", el("span", "name", card.name, card.status), card.profit, el("em", "", card.today, card.slot));
      card.node.type = "button";
      card.node.onclick = () => select(row.id);
      cards[row.id] = card;
    }
    const card = cards[row.id], { status, account } = row;
    if ($("accounts").children[idx + 1] !== card.node) $("accounts").insertBefore(card.node, $("accounts").children[idx + 1] || null);
    card.node.setAttribute("aria-current", String(detail !== null && row.id === detail.id));
    card.name.textContent = card.name.title = row.name;
    card.status.className = "status " + statusTone(status);
    card.state.textContent = !status.ready ? (status.connected ? "잔고 조회 중" : "연결 안 됨") : status.isRun ? (status.isBlocked ? "매수 멈춤" : "실행중") : "정지";
    card.profit.textContent = `${signed(account.profit)}원 (${percent(account.profitRate)})`;
    card.profit.className = tone(account.profit);
    card.today.textContent = `오늘 실현 ${signed(account.todayProfit)}원`;
    card.today.className = tone(account.todayProfit);
    card.slot.textContent = ` · 종목 ${account.slotUsed}/${account.slotMax}`;
  });

  const sum = key => accounts.reduce((total, row) => total + row.account[key], 0);
  const today = sum("todayProfit"), offline = accounts.filter(row => !row.status.ready).length;
  setText("tProfit", signed(sum("profit")) + "원", tone(sum("profit")));
  $("tToday").replaceChildren(el("span", tone(today), `오늘 실현 ${signed(today)}원`), offline ? ` · 연결 안 된 계좌 ${offline}개` : "");
  setText("tBuy", `매입 ${won(sum("buyAmount"))}원 / 사용 한도 합계 `
    + (accounts.some(row => row.account.capitalLimit === 0) ? "제한 없음" : won(sum("capitalLimit")) + "원"));
}

const statusTone = status => (status.ready ? (status.isBlocked ? "" : status.isRun ? "ok" : "off") : status.connected ? "" : "bad");

// 계좌를 바꾼다. 서버가 선택한 계좌의 내용을 보내면 화면이 바뀐다
let selected = localStorage.getItem("account") || "";
function select(id) {
  selected = id;
  localStorage.setItem("account", id);
  if (socket.readyState === WebSocket.OPEN) socket.send(id);
}

function renderDetail(next) {
  state = next;
  const { status, account } = state;
  setText("accountName", state.name);
  $("status").className = "status " + statusTone(status);
  $("status").lastElementChild.textContent = status.message;

  $("run").textContent = status.isRun ? "정지" : "시작";
  $("run").className = status.isRun ? "primary stop" : "primary";
  $("run").disabled = !status.isRun && !status.ready;
  $("condition").disabled = status.isRun;
  $("reload").disabled = status.isRun || !status.connected;
  if (changed("conditions", state.conditions)) {
    const isAuto = row => row.seq.startsWith("auto:");
    $("condition").replaceChildren(...[["자동 선정", state.conditions.filter(isAuto)], ["영웅문 조건식", state.conditions.filter(row => !isAuto(row))]].map(([title, rows]) => {
      const group = el("optgroup", "", ...rows.map(row => new Option(row.name, row.seq, false, row.name === state.condition)));
      if (!rows.length) group.append(Object.assign(new Option("저장한 조건식이 없습니다", ""), { disabled: true }));
      group.label = title;
      return group;
    }));
  }

  setText("kProfit", signed(account.profit) + "원", tone(account.profit));
  setText("kProfitRate", percent(account.profitRate));
  setText("kToday", signed(account.todayProfit) + "원", tone(account.todayProfit));
  setText("kOrderable", won(account.orderable) + "원");
  setText("kCash", "계좌 현금 " + won(account.cash) + "원");
  setText("kBuy", won(account.buyAmount) + "원");
  setText("kNow", "평가금액 " + won(account.nowAmount) + "원");
  setText("kSlot", `${account.slotUsed} / ${account.slotMax}`);

  setText("stockHint", state.settings.currentTab === 0 ? "매도 가격을 넘은 뒤 매도비율이 63%를 넘는 순간에 팝니다." : "매도 가격을 넘으면 바로 팝니다.");
  if (changed("stocks", state.stocks)) drawStocks();
  if (changed("orders", state.orders)) drawOrders();
  if (changed("cons", state.conStocks)) drawConStocks();
  if (changed("logs", state.logs)) drawLogs();
  if (changed("bans", state.banList)) drawBans();
}

function drawStocks() {
  const rows = state.stocks.map(row => {
    const node = el("div", "stock",
      el("div", "", el("b", "", row.stockName), el("small", "", `${row.stockCode} · ${won(row.stockCount)}주`)),
      el("div", "right", el("b", "", won(row.nowPrice)), el("small", "", "평단 " + won(row.averagePrice))),
      el("div", "", el("b", tone(row.profit), signed(row.profit) + "원"), el("small", "", "순수익 " + percent(row.profitRate))),
      ladder(row),
      el("div", "right", el("b", "", row.addCount + "회"), el("small", "", "추가매수")));
    return node;
  });
  $("stocks").replaceChildren(...(rows.length ? rows : [el("p", "empty", "보유종목이 없습니다. 자동매매를 시작하면 감시 종목 중에서 매수 신호가 나온 종목을 삽니다.")]));
}

// 다음 추가매수 가격과 매도 가격 사이에서 현재가의 위치(세로선은 수수료를 포함한 본전 가격)
function ladder(row) {
  const low = row.addBuyPrice || Math.min(row.averagePrice * 0.9, row.nowPrice);
  const at = price => Math.max(0, Math.min(100, (price - low) / (row.sellPrice - low) * 100));
  const now = at(row.nowPrice), even = at(row.breakEvenPrice);
  const fill = el("i", "fill" + (now > even ? " up" : ""));
  fill.style.left = Math.min(now, even) + "%";
  fill.style.width = Math.abs(now - even) + "%";
  const evenMark = el("i", "even"), nowMark = el("i", "now");
  evenMark.style.left = even + "%";
  nowMark.style.left = now + "%";

  const buyText = row.addBuyPrice ? `추가매수 ${won(row.addBuyPrice)} 이하` : "추가매수 안 함";
  const node = el("div", "ladder", el("div", "track", fill, evenMark, nowMark),
    el("div", "ends", el("span", "", buyText), el("span", "", `매도 ${won(row.sellPrice)} 이상`)));
  node.title = `${buyText} · 본전 ${won(row.breakEvenPrice)} · 현재가 ${won(row.nowPrice)} · 매도 ${won(row.sellPrice)} 이상 (예상가격)`;
  return node;
}

function table(id, names, rows, emptyText) {
  const cell = (tag, value) => el(tag, "", value instanceof Node ? value : String(value));
  $(id).replaceChildren(...(rows.length
    ? [el("thead", "", el("tr", "", ...names.map(name => cell("th", name)))),
       el("tbody", "", ...rows.map(row => el("tr", "", ...row.map(value => cell("td", value)))))]
    : [el("tbody", "", el("tr", "", el("td", "empty", emptyText)))]));
}

function drawOrders() {
  setText("orderCount", state.orders.length ? state.orders.length + "건" : "");
  table("orders", ["종목", "구분", "주문가", "남은/주문"], state.orders.map(row => [
    row.stockName,
    el("span", row.hogaGb === "+매수" ? "up" : "down", row.title + (row.isCancel ? " (취소중)" : "")),
    won(row.orderPrice), `${won(row.missCount)} / ${won(row.orderCount)}`,
  ]), "미체결 주문이 없습니다.");
}

function drawConStocks() {
  setText("conCount", state.conStocks.length ? state.conStocks.length + "종목" : "");
  table("cons", ["종목", "현재가", "등락율", "순간강도", "매도비율"], state.conStocks.map(row => [
    row.stockName || row.stockCode, won(row.nowPrice), el("span", tone(row.changeRate), percent(row.changeRate)),
    row.momentCount > 50 ? row.momentStrength + "%" : `수집중 ${row.momentCount}/51`,
    row.momentCount > 50 ? row.momentSell + "%" : "-",
  ]), "자동매매를 시작하면 감시할 종목이 표시됩니다.");
}

function drawLogs() {
  $("logs").replaceChildren(...state.logs.toReversed().map(row => el("div", "log " + row.kind,
    el("time", "", row.time),
    el("p", "", el("b", { buy: "up", sell: "down" }[row.kind] || "", row.title), " " + row.message + (row.repeat > 1 ? ` (${row.repeat}회)` : "")))));
}

function drawBans() {
  setText("banCount", state.banList.length ? state.banList.length + "종목" : "");
  $("unbanAll").hidden = !state.banList.length;
  $("bans").replaceChildren(...(state.banList.length ? state.banList.map(row => {
    const button = el("button", "", row.stockName + " ✕");
    button.type = "button";
    button.title = "재매수금지 해제";
    button.onclick = () => action(button, "unban", { stockCode: row.stockCode });
    return button;
  }) : [el("p", "empty", "오늘 매매한 종목이 여기에 표시되고, 하루 동안 다시 사지 않습니다.")]));
}

// ---------------------------------------------------------------- 설정
// [설정ID, 이름, 단위/선택지, 설명, 사용조건]
const isTrailing = v => v.currentTab === 0, isStopLoss = v => v.currentTab === 1;
const FIELDS = [
  ["계좌", [["accountName", "계좌 이름", "text", "비워 두면 계좌번호 끝 4자리로 표시합니다."]]],
  ["자금", [
    ["vCapitalLimit", "사용할 최대 금액", "원", "계좌에 돈이 더 있어도 이 금액까지만 매수합니다. 0이면 제한하지 않습니다."],
    ["vTradeMaxCount", "최대 종목 수", "종목", "보유종목과 매수 진행중인 종목을 합친 수입니다."],
    ["vBuyRate", "신규매수 금액", [[false, "금액지정"], [true, "비율지정"]]],
    ["vBuyAmountValue", "1종목 신규매수 금액", "원", null, v => !v.vBuyRate],
    ["vBuyRateValue", "비율", "%", "비율지정일 때 1회 매수비율이며, 금액지정일 때도 이 비율만큼은 추가매수용으로 남겨 둡니다."],
  ]],
  ["자동 선정 기준", [
    ["vPickMarketCap", "시가총액 최소", "조원", "자동 선정 · 대형주에만 사용합니다. 관리종목, 거래정지, 투자경고 종목은 항상 제외합니다. 기준을 넓히면 확인할 종목이 늘어나 고르는 시간도 길어집니다."],
    ["vPickAmount", "하루 거래대금 최소", "억원", "최근 20일 평균"],
    ["vPickMaxPrice", "주가 최대", "원", "신규매수 금액보다 비싼 종목은 1주도 살 수 없습니다."],
    ["vPickRange", "하루 변동폭 최대", "%", "최근 20일 동안 하루 고가와 저가 차이의 평균입니다. 작을수록 크게 떨어질 가능성이 낮습니다."],
    ["vPickSurge", "최근 60일 상승률 제한", "%", "이보다 많이 오른 종목은 제외합니다."],
  ]],
  ["매매 시간", [["vRunStartTime", "시작", "time"], ["vRunEndTime", "종료", "time"]]],
  ["매매 방식", [
    ["currentTab", "방식", [[0, "분할매도"], [1, "전량매도"]], "분할매도는 기존 TrailingStop 탭, 전량매도는 StopLoss 탭과 같습니다. 두 방식 모두 손절하지 않고, 손실율에 도달하면 보유수량의 2배를 추가매수합니다."],
    ["vtsTargetProfit", "목표 순수익율", "%", "1.5% 이상", isTrailing],
    ["vtsTargetLoss", "추가매수 기준 손실율", "%", null, isTrailing],
    ["vtsTouchDivideBuyActive", "추가매수 사용", "check", null, isTrailing],
    ["vtsTouchDivideRate", "목표 도달 시 분할매도 비율", "%", null, isTrailing],
    ["vtsTouchDivideServeRate", "보존수익 비율", "%", "분할매도 이후 수익율이 목표의 이 비율보다 낮아지면 수익보존 매도를 시도합니다. 이때도 순수익 1.5% 미만이면 팔지 않습니다.", isTrailing],
    ["vslTargetProfit", "목표 순수익율", "%", "1.5% 이상", isStopLoss],
    ["vslTargetLoss", "추가매수 기준 손실율", "%", null, isStopLoss],
    ["vslTouchDivideBuyActive", "추가매수 사용", "check", null, isStopLoss],
  ]],
  ["미체결 주문", [
    ["vOrderCancelSecActive", "자동 취소", "check", "이 프로그램에서 낸 주문만 취소합니다."],
    ["vOrderCancelSec", "취소까지 대기시간", "초", null, v => v.vOrderCancelSecActive],
  ]],
];
const inputs = {};

function buildSettings() {
  $("fields").replaceChildren(...FIELDS.map(([title, fields]) => el("fieldset", "", el("legend", "", title), ...fields.map(([key, name, type, hint, use]) => {
    let input;
    if (Array.isArray(type)) {
      input = el("select", "", ...type.map(([value, text]) => new Option(text, JSON.stringify(value))));
    } else {
      input = el("input");
      input.type = { check: "checkbox", time: "time", text: "text" }[type] || "number";
      if (type === "text") input.maxLength = 20;
      if (input.type === "number") input.step = "any";
    }
    input.id = "set-" + key;
    const label = el("label", "", name + (typeof type === "string" && !["check", "time", "text"].includes(type) ? ` (${type})` : ""));
    label.htmlFor = input.id;
    const row = el("div", "field", label, input, hint ? el("p", "hint", hint) : null);
    inputs[key] = { input, type, use, row };
    return row;
  }))));
}

function readSettings() {
  return Object.fromEntries(Object.entries(inputs).map(([key, { input, type }]) => [key,
    Array.isArray(type) ? JSON.parse(input.value) : type === "check" ? input.checked : type === "time" ? input.value.replace(":", "") : input.value]));
}

function updateFields() {
  const values = readSettings();
  for (const { use, row } of Object.values(inputs)) {
    if (use) row.hidden = !use(values);
  }
}

let settingAccount = null;  // 설정창을 연 계좌
$("openSettings").onclick = () => {
  if (!state) return;
  settingAccount = { id: state.id, name: state.name };
  setText("settingTitle", `설정 · ${state.name}`);
  for (const [key, { input, type }] of Object.entries(inputs)) {
    const value = key === "accountName" ? state.customName : state.settings[key];
    if (Array.isArray(type)) input.value = JSON.stringify(value);
    else if (type === "check") input.checked = value;
    else input.value = type === "time" ? value.slice(0, 2) + ":" + value.slice(2) : value;
  }
  setText("settingError", "");
  updateFields();
  $("settings").showModal();
};
$("closeSettings").onclick = () => $("settings").close();
$("settingForm").oninput = updateFields;
$("settingForm").onsubmit = async event => {
  event.preventDefault();
  try {
    await post("settings", { ...readSettings(), account: settingAccount.id });
    $("settings").close();
    toast(`${settingAccount.name}: 설정을 저장하였습니다.`);
  } catch (error) {
    // 설정ID 대신 화면에 표시한 이름으로 바꿔서 안내한다
    const [key, ...rest] = error.message.split(": ");
    setText("settingError", inputs[key] ? `${inputs[key].row.firstChild.textContent}: ${rest.join(": ")}` : error.message);
  }
};

// 실전투자는 시작할 때마다 실제 돈으로 거래할 내용을 보여 주고 확인받는다
function confirmReal() {
  const { settings: s, stocks } = state;
  return confirm([
    "[실전투자] 실제 돈으로 자동매매를 시작합니다.", "",
    `계좌: ${state.name}`,
    `종목을 고르는 방식: ${$("condition").selectedOptions[0]?.textContent ?? "-"}`,
    `사용할 최대 금액: ${s.vCapitalLimit ? won(s.vCapitalLimit) + "원" : "제한 없음(계좌의 모든 돈)"}`,
    `1종목 신규매수 금액: ${s.vBuyRate ? s.vBuyRateValue + "%" : won(s.vBuyAmountValue) + "원"} · 최대 ${s.vTradeMaxCount}종목`, "",
    "손절하지 않습니다. 떨어지면 추가매수하고, 돈이 부족하면 오를 때까지 보유합니다.",
    stocks.length ? `지금 이 계좌에 있는 ${stocks.length}종목도 추가매수하고 팝니다: ${stocks.map(row => row.stockName).join(", ")}`
      : "이 계좌에서 직접 산 종목도 추가매수하고 팝니다.", "",
    "시작할까요?",
  ].join("\n"));
}

$("run").onclick = event => {
  if (state.status.isRun) action(event.target, "stop");
  else if (!all.isReal || confirmReal()) action(event.target, "start", { seq: $("condition").value, isConfirmed: all.isReal });
};
$("reload").onclick = event => action(event.target, "conditions");
$("unbanAll").onclick = event => action(event.target, "unban");
$("stopAll").onclick = () => post("stopAll").catch(error => toast(error.message));
$("openGuide").onclick = () => { isGuide = true; render(all); };
$("closeGuide").onclick = () => { isGuide = false; render(all); };

// ---------------------------------------------------------------- 연결
let socket;
function connect() {
  socket = new WebSocket(`ws://${location.host}/ws`);
  socket.onopen = () => socket.send(selected);
  socket.onmessage = event => render(JSON.parse(event.data));
  socket.onclose = () => {
    $("server").hidden = false;
    for (const id of ["server", "status"]) {
      $(id).className = "status bad";
      $(id).lastElementChild.textContent = "프로그램이 실행되고 있지 않습니다. 다시 연결하고 있습니다.";
    }
    for (const id of ["run", "stopAll"]) $(id).disabled = true;
    setTimeout(connect, 2000);
  };
}
buildSettings();
connect();

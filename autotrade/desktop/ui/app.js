// 畫面：把背景每秒送來的那一包東西畫出來。
// 這裡能叫的指令只有七個，全部只跟「交易程式這支程序」與這個視窗有關；唯一碰到交易設定的是選微台或小台。
// 沒有任何下單、開始自動交易的呼叫
//（core/tests/guard.rs 會擋）。

(function () {
  "use strict";

  const { invoke } = window.__TAURI__.core;
  const { listen } = window.__TAURI__.event;

  const $ = (id) => document.getElementById(id);
  const TONES = ["tone-ok", "tone-standby", "tone-warn", "tone-bad", "tone-off", "tone-info"];
  // 紀錄裡每一行是誰講的
  const WHO = {
    "": "總管",
    run: "交易",
    ticks: "行情",
    relay: "指令",
    relay_watchdog: "指令備援",
    watchdog: "看門",
    desktop: "本程式",
  };
  const CHECK_MARK = { ok: "✓", info: "…", warn: "!", bad: "✕" };

  let onlyImportant = false;
  let lastLogKey = "";
  let problemTimer = 0;
  let running = false;
  let productNow = "";

  function setTone(el, tone) {
    el.classList.remove(...TONES);
    el.classList.add("tone-" + tone);
  }

  function setLamp(prefix, lamp) {
    setTone($(prefix + "-lamp"), lamp.tone);
    $(prefix + "-label").textContent = lamp.label;
    $(prefix + "-detail").textContent = lamp.detail;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function money(value) {
    const rounded = Math.round(value);
    const sign = rounded > 0 ? "+" : rounded < 0 ? "−" : "";
    return sign + Math.abs(rounded).toLocaleString("zh-TW") + " 元";
  }

  function price(value) {
    return Number.isInteger(value) ? value.toLocaleString("zh-TW") : String(value);
  }

  function gainClass(node, value) {
    node.classList.toggle("gain", value > 0);
    node.classList.toggle("loss", value < 0);
  }

  function lineItem(line) {
    const item = el("li", "kind-" + line.kind);
    item.append(el("span", "when", line.time));
    item.append(el("span", "who", WHO[line.source] !== undefined ? WHO[line.source] : line.source));
    const what = el("span", "what", line.text);
    if (line.repeats > 1) what.append(el("span", "times", "×" + line.repeats));
    item.append(what);
    return item;
  }

  function showProblem(text) {
    const box = $("problem");
    box.textContent = text;
    box.classList.remove("hidden");
    clearTimeout(problemTimer);
    problemTimer = setTimeout(() => box.classList.add("hidden"), 8000);
  }

  // 要再確認一次的動作（關掉交易程式、整個結束）
  function ask(title, text, yes) {
    return new Promise((resolve) => {
      const dialog = $("ask");
      $("ask-title").textContent = title;
      $("ask-text").textContent = text;
      $("ask-yes").textContent = yes;
      const done = (answer) => {
        $("ask-yes").onclick = null;
        $("ask-no").onclick = null;
        dialog.oncancel = null;
        if (dialog.open) dialog.close();
        resolve(answer);
      };
      $("ask-yes").onclick = () => done(true);
      $("ask-no").onclick = () => done(false);
      dialog.oncancel = () => done(false);
      if (!dialog.open) dialog.showModal();
      $("ask-no").focus();
    });
  }

  function renderDay(snap) {
    const day = snap.day;
    $("day-body").classList.toggle("hidden", !day);
    $("day-note").classList.toggle("hidden", !!day);
    $("day-note").textContent = snap.day_note;
    $("day-mode").textContent = day ? day.mode : "";
    $("day-what").textContent = day ? day.symbol + "　" + day.strategy : "";
    if (!day) return;

    setLamp("day", day.lamp);
    const pnl = $("k-pnl");
    pnl.textContent = money(day.day_pnl_twd);
    gainClass(pnl, day.day_pnl_twd);
    $("k-pnl-note").textContent = "已經落袋 " + money(day.realized_twd);
    $("k-pos").textContent = day.position_text;
    $("k-open").textContent = day.position === 0 ? "" : "還沒落袋 " + money(day.open_pnl_twd);
    $("k-entries").textContent =
      day.max_entries === null ? day.entries + " 次" : day.entries + " / " + day.max_entries + " 次";
    $("k-costs").textContent = "手續費與稅 " + Math.round(day.costs_twd).toLocaleString("zh-TW") + " 元";
    $("k-last").textContent = day.last_price > 0 ? price(day.last_price) : "—";
    $("k-last-time").textContent = day.last_time;

    const body = $("fills").tBodies[0];
    body.replaceChildren(
      ...day.fills.map((fill) => {
        const row = el("tr");
        row.append(el("td", "when", fill.time));
        row.append(el("td", fill.side === "買" ? "side-buy" : "side-sell", fill.side));
        row.append(el("td", "num", fill.qty + " 口"));
        row.append(el("td", "num", price(fill.price)));
        const gain = el("td", "num", fill.pnl_twd === 0 ? "" : money(fill.pnl_twd));
        gainClass(gain, fill.pnl_twd);
        row.append(gain);
        return row;
      }),
    );
    $("fills-empty").classList.toggle("hidden", day.fills.length > 0);

    $("events").replaceChildren(
      ...day.events.map((event) => {
        const item = el("li", event.serious ? "serious" : "");
        item.append(el("span", "when", event.time));
        item.append(el("span", "who", event.label));
        item.append(el("span", "what", event.text));
        return item;
      }),
    );
    $("events-empty").classList.toggle("hidden", day.events.length > 0);
  }

  // 元大帳戶的餘額（A-026）：agent 沒在查就整塊不出現
  function renderAccount(snap) {
    const account = snap.account;
    $("card-account").classList.toggle("hidden", !account);
    if (!account) return;
    setLamp("account", account.lamp);
    $("account-who").textContent = account.account + (account.checked ? "　查到 " + account.checked : "");
    $("account-tiles").replaceChildren(
      ...account.tiles.map((tile) => {
        const box = el("div", "tile" + (tile.bad ? " tile-bad" : ""));
        box.append(el("div", "tile-name", tile.label));
        box.append(el("div", "tile-value", tile.value));
        box.append(el("div", "tile-note", tile.sub));
        return box;
      }),
    );
  }

  function renderLog(snap) {
    const list = $("log");
    const last = snap.log.length ? snap.log[snap.log.length - 1] : null;
    const key = snap.log.length + "|" + (last ? last.date + last.time + last.text + last.repeats : "");
    if (key === lastLogKey) return; // 沒有新的就不重畫，使用者才能選字、往回捲
    lastLogKey = key;
    const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    list.replaceChildren(...snap.log.map(lineItem));
    if (atBottom) list.scrollTop = list.scrollHeight;
    $("log-empty").classList.toggle("hidden", snap.log.length > 0);
  }

  function render(snap) {
    if (!snap) return;
    $("clock").textContent = snap.clock;
    $("today").textContent = snap.today;
    setLamp("top", snap.lamp);
    document.title = "twquant 交易程式｜" + snap.lamp.label;

    setLamp("agent", snap.agent.lamp);
    $("btn-start").disabled = !snap.agent.can_start;
    $("btn-stop").disabled = !snap.agent.can_stop;
    running = snap.agent.can_stop;
    productNow = snap.product_label;
    liveNow = snap.live_trading;
    document.querySelectorAll("[data-live]").forEach((button) => {
      const on = (button.dataset.live === "on") === snap.live_trading;
      button.classList.toggle("on", on);
      button.setAttribute("aria-checked", on ? "true" : "false");
    });
    if (!lossLimitTyping && document.activeElement !== $("loss-limit")) {
      $("loss-limit").value = String(snap.loss_limit === null ? snap.loss_limit_default : Math.round(snap.loss_limit));
    }
    $("loss-limit-note").textContent = snap.loss_limit_error
      ? snap.loss_limit_error
      : snap.loss_limit === null
        ? "還沒設定（框裡是預設值，按「儲存」才會寫進去）。當天虧到這個金額就停手、平倉。"
        : "當天虧到這個金額就停手、平倉，當天不再進場。";
    $("product-now").textContent = snap.product_label;
    document.querySelectorAll("[data-product]").forEach((button) => {
      const on = button.dataset.product === snap.product_label;
      button.setAttribute("aria-checked", on ? "true" : "false");
      button.classList.toggle("on", on);
    });
    $("console").classList.toggle("hidden", snap.console_tail.length === 0);
    $("console-lines").textContent = snap.console_tail.join("\n");

    setLamp("heart", snap.heartbeat);
    $("record").replaceChildren(...snap.record.map(lineItem));
    $("record-empty").classList.toggle("hidden", snap.record.length > 0);

    renderDay(snap);
    renderAccount(snap);

    $("checks").replaceChildren(
      ...snap.checks.map((check) => {
        const item = el("li", "tone-" + check.level);
        item.append(el("span", "mark", CHECK_MARK[check.level] || "?"));
        const words = el("div");
        words.append(el("div", "check-title", check.title));
        words.append(el("div", "check-detail", check.detail));
        item.append(words);
        return item;
      }),
    );

    const auto = $("autostart");
    auto.disabled = snap.autostart === null;
    if (document.activeElement !== auto) auto.checked = snap.autostart === true;
    $("autostart-note").textContent =
      snap.autostart === null
        ? "讀不到 Windows 的設定，現在改不了。"
        : snap.autostart
          ? "已經打開：登入 Windows 後自己開起來，待在右下角。"
          : "現在是關的：重開機之後要自己記得打開這個程式。";
    $("btn-data").disabled = !snap.data_dir;
    $("version").textContent = "版本 " + snap.version;

    renderLog(snap);
  }

  async function refresh() {
    try {
      render(await invoke("get_snapshot"));
    } catch (error) {
      showProblem("讀不到狀態：" + error);
    }
  }

  $("btn-start").addEventListener("click", async () => {
    try {
      await invoke("start_agent");
      await refresh();
    } catch (error) {
      showProblem(String(error));
    }
  });

  $("btn-stop").addEventListener("click", async () => {
    const sure = await ask(
      "要關掉交易程式嗎？",
      "關掉之後這台電腦不接行情、不聽網站的指令，也不會交易，直到你再打開。手上如果有部位，請先到網站處理。",
      "關掉交易程式",
    );
    if (!sure) return;
    try {
      await invoke("stop_agent");
      await refresh();
    } catch (error) {
      showProblem(String(error));
    }
  });

  async function askQuit() {
    const sure = await ask(
      "要整個結束嗎？",
      "會把交易程式一起關掉：不接行情、不聽指令、不交易。只是不想看到視窗的話，按右上角的叉叉就好，它會留在右下角繼續跑。",
      "整個結束",
    );
    if (!sure) return;
    try {
      await invoke("quit_app");
    } catch (error) {
      showProblem(String(error));
    }
  }
  $("btn-quit").addEventListener("click", askQuit);

  // 換交易商品：交易程式在跑的話會重開一次，先問
  document.querySelectorAll("[data-product]").forEach((button) => {
    button.addEventListener("click", async () => {
      const want = button.dataset.product;
      if (want === productNow) return;
      if (running) {
        const sure = await ask(
          "要換成" + want + "嗎？",
          "交易程式會先收尾、再照" + want + "重開（大約十幾秒）。今天的模擬會從開盤照" + want +
            "重新算一遍。手上如果有部位，請先到網站處理。",
          "換成" + want,
        );
        if (!sure) return;
      }
      try {
        await invoke("set_product", { product: want });
        await refresh();
      } catch (error) {
        showProblem(String(error));
      }
    });
  });

  // 真單送出（AC17）：打開一定要再確認一次
  let liveNow = false;
  document.querySelectorAll("[data-live]").forEach((button) => {
    button.addEventListener("click", async () => {
      const want = button.dataset.live === "on";
      if (want === liveNow) return;
      const sure = await ask(
        want ? "要打開真單送出嗎？" : "要關掉真單送出嗎？",
        want
          ? "打開後交易程式會真的把委託送到元大，成交就是真的錢。交易程式會先收尾、再重開（大約十幾秒）；網站上按「開始自動交易」之後才會進場。"
          : "關掉後只跑模擬，不會再送真的委託。手上如果有真的部位，請先到網站平倉。交易程式會重開一次。",
        want ? "打開，送真單" : "關掉",
      );
      if (!sure) return;
      try {
        await invoke("set_live_trading", { on: want });
        await refresh();
      } catch (error) {
        showProblem(String(error));
      }
    });
  });

  // 每日虧損上限（AC16）
  let lossLimitTyping = false;
  $("loss-limit").addEventListener("input", () => {
    lossLimitTyping = true;
  });
  $("btn-loss-limit").addEventListener("click", async () => {
    const value = Math.round(Number($("loss-limit").value));
    if (!Number.isFinite(value) || value <= 0) {
      showProblem("每日虧損上限要是大於 0 的整數（元）");
      return;
    }
    if (running) {
      const sure = await ask(
        "每日虧損上限改成 " + value.toLocaleString("zh-TW") + " 元？",
        "交易程式會先收尾、再照新的上限重開（大約十幾秒）。",
        "改成 " + value.toLocaleString("zh-TW") + " 元",
      );
      if (!sure) return;
    }
    try {
      await invoke("set_loss_limit", { value });
      lossLimitTyping = false;
      await refresh();
    } catch (error) {
      showProblem(String(error));
    }
  });

  $("autostart").addEventListener("change", async (event) => {
    const want = event.target.checked;
    try {
      event.target.checked = await invoke("set_autostart", { on: want });
    } catch (error) {
      event.target.checked = !want;
      showProblem(String(error));
    }
  });

  $("btn-site").addEventListener("click", () => {
    invoke("open_place", { which: "website" }).catch((error) => showProblem(String(error)));
  });
  $("btn-data").addEventListener("click", () => {
    invoke("open_place", { which: "data" }).catch((error) => showProblem(String(error)));
  });
  $("btn-install").addEventListener("click", () => {
    invoke("open_place", { which: "install" }).catch((error) => showProblem(String(error)));
  });

  $("only-important").addEventListener("change", (event) => {
    onlyImportant = event.target.checked;
    $("log").classList.toggle("important-only", onlyImportant);
  });

  // 這是一個程式的視窗，不是網頁：關掉右鍵選單（選字複製仍然可以用 Ctrl+C）
  document.addEventListener("contextmenu", (event) => event.preventDefault());

  listen("snapshot", (event) => render(event.payload));
  listen("ask-quit", () => askQuit());
  refresh();
})();

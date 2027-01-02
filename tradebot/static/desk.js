"use strict";

let deskVersion=0;
let deskTab="review";
function showDesk(next){
  if(account.personal_demo)next="review";
  deskTab=next;
  select("data-desk",next);
  $("deskView").hidden=next!=="review";
  $("deskChat").hidden=$("clearChat").hidden=next!=="chat";
  if(next==="review")loadDesk();
  else renderAgent();
}

async function loadDesk(){
  const version=++deskVersion, proof=tg?.initData, requestPair=symbol;
  $("deskSymbol").innerHTML=pair(symbol);
  $("deskRefresh").disabled=true;
  $("deskResult").innerHTML=empty("Проверяю свечи и стакан…");
  try{
    const d=await api("desk?symbol="+encodeURIComponent(symbol),undefined,{current:()=>version===deskVersion});
    if(version!==deskVersion||d.symbol!==symbol||terminalLocked)return;
    const share=d.bid_share*100, no=d.verdict==="NO-GO", idea=d.idea;
    const verdict=no?"Ждать":idea.side==="Buy"?"Лонг":"Шорт";
    const note=no?d.reasons.join(" · "):idea.thesis.join(" · ");
    const tendency=d.ema50>d.ema200?"выше":"ниже";
    const change=d.change>0?"рост":"снижение";
    const money=v=>new Intl.NumberFormat("ru-RU",{notation:"compact",maximumFractionDigits:1}).format(v);
    $("deskResult").innerHTML=`
      <section class="decision panel">
        <div class="row"><span class="title">${icon("spark")} Сигнал стратегии</span><small>${period(d.interval)} · ${date(d.time)}</small></div>
        <div class="row"><h2 class="${no?"":idea.side==="Buy"?"green":"red"}">${verdict}</h2><span class="tag">${esc(d.regime)}</span></div>
        <p>${esc(note)}</p>
        ${idea?facts([["Вход",px(idea.entry)],["Стоп",px(idea.stop)],["Цель",px(idea.target)],["R/R",num(idea.rr)]]):""}
      </section>
      <section class="panel">
        <div class="row"><h3>Баланс стакана</h3><small>${d.levels} уровней · USDT</small></div>
        <div class="depthNumbers"><b class="green">${num(share,1)}%</b><b class="red">${num(100-share,1)}%</b></div>
        <div class="depthTrack"><span style="width:${share}%"></span></div>
        <div class="row"><small>Покупка · ${money(d.bid_value)}</small><small>Продажа · ${money(d.ask_value)}</small></div>
        <div class="figures">${facts([["Спред, б.п.",num(d.spread,2)],["RSI 14",num(d.rsi,1)],["ATR 14",px(d.atr)]])}</div>
      </section>
      <section class="panel">
        <h3>Что учли агенты</h3>
        <div class="opinion"><b>Тренд</b><p>EMA50 ${tendency} EMA200. За 24 свечи ${change} на ${num(Math.abs(d.change))}%.</p></div>
        <div class="opinion"><b>Режим</b><p>${esc(d.regime_reason)}</p></div>
        <small>Снимок на момент запроса. Анализ по правилам без отправки ордеров. Последнее закрытие · ${date(d.closed)}</small>
        <div id="fundingHistory"><button id="fundingButton" class="secondary block">История фандинга</button></div>
        <div id="secondOpinion"></div>
        <button class="primary" data-go="lab" data-research>Проверить на истории ${icon("arrow")}</button>
      </section>`;
    $("fundingButton").onclick=()=>loadFunding(d.symbol,version);
    if(d.review_enabled){
      $("secondOpinion").innerHTML='<button class="secondary block" id="review">Второе мнение OpenAI</button>';
      $("review").onclick=()=>askReview(d.ref,version,proof,requestPair);
    }
  }catch(e){if(version===deskVersion)$("deskResult").innerHTML=empty(e.message);}
  finally{if(version===deskVersion)$("deskRefresh").disabled=false;}
}
async function loadFunding(pair,version){
  const target=$("fundingHistory"), proof=tg?.initData;
  const current=()=>!!proof&&proof===tg?.initData&&!terminalLocked&&version===deskVersion&&target?.isConnected&&pair===symbol;
  if(!current())return;
  target.innerHTML=empty("Загружаю ставки Bybit…");
  try {
    const data=await api("funding?symbol="+encodeURIComponent(pair),undefined,{current});
    if(!current())return;
    const rates=data?.rates, observed=data?.time;
    // Match the public funding adapter receipt before displaying any values.
    if(data?.symbol!==pair||!Number.isSafeInteger(observed)||observed<=0||observed>8.64e15||
      !Array.isArray(rates)||rates.length<1||rates.length>8||!rates.every((row,i)=>
        Number.isSafeInteger(row?.ts)&&row.ts>(i?rates[i-1].ts:0)&&row.ts<=observed&&
        Number.isFinite(row.rate)&&Number.isFinite(row.rate*1000)))
      throw Error("Некорректная история фандинга");
    const last=rates.at(-1);
    const direction=last.rate>0?"Лонги заплатили шортам":last.rate<0?"Шорты заплатили лонгам":"Нулевое начисление";
    const rate=v=>(v>0?"+":"")+num(v*100,4)+"%";
    target.innerHTML=`<div class="stack"><div class="row"><b>Фандинг Bybit</b><span class="badge ${tone(last.rate)}">${rate(last.rate)}</span></div>
      <p>${date(last.ts/1000)} · ${direction}. На 1 000 USDT номинала — ${num(Math.abs(last.rate)*1000,4)} USDT.</p>
      <details><summary>Начисления · ${rates.length}</summary>
      ${rates.slice().reverse().map(r=>line(date(r.ts/1000),rate(r.rate),tone(r.rate))).join("")}
      <small>Последние доступные ставки. Интервал между начислениями может меняться. Фандинг не включён в симуляцию.</small></details></div>`;
  } catch(e){
    if(!current())return;
    target.innerHTML=`<p>${esc(e.message)}</p><button class="secondary block">Повторить</button>`;
    target.querySelector("button").onclick=()=>{if(current())return loadFunding(pair,version);};
  }
}
function askReview(ref,version,proof,requestPair){
  const current=()=>!!proof&&proof===tg?.initData&&requestPair===symbol&&
    version===deskVersion&&tab==="desk"&&deskTab==="review"&&!terminalLocked;
  if(!current())return;
  modal("Второе мнение",`<p>В OpenAI уйдут только рыночные показатели этого снимка. Один запрос оплачивается по тарифу оператора. Модель не может совершить сделку.</p><button class="primary" id="requestReview">Запросить разбор</button>`);
  const issued=modalId, button=$("requestReview");
  button.onclick=e=>{
    if(issued!==modalId||!sheet.open||!button.isConnected)return;
    if(!current()){
      sheet.close();
      toast("Сеанс или разбор изменился. Откройте актуальный разбор.");
      return;
    }
    return submit(e.currentTarget,async active=>{
      const present=()=>active()&&current();
      const retire=()=>{if(active()&&!current())sheet.close();};
      let r;
      try{r=await api("desk/review",{ref},{current:present});}
      catch(e){
        if(!present()){retire();return;}
        throw e;
      }
      if(!present()){retire();return;}
      sheet.close();
      $("secondOpinion").innerHTML=`<div class="stack"><div class="row"><h3>OpenAI</h3><span class="tag">${esc(r.final)}</span></div>
      <p><b class="green">За рост</b> · ${esc(r.bull)}</p><p><b class="red">За падение</b> · ${esc(r.bear)}</p>
      <p>Отмена идеи · ${esc(r.invalidation)}</p></div>`;
    });
  };
}

const benches={base:"Базовая",filtered:"Отбор режимов",trend:"Тренд MA50"};
function walkReport(w,maxDd){
  if(w==null)return ""; // Older saved reports need not include the optional block.
  const unavailable=()=>empty("Данные по периодам неполные");
  const count=n=>Number.isSafeInteger(n)&&n>=0;
  const stamp=n=>count(n)&&n<=8.64e15;
  const windows=w.windows;
  if(!Array.isArray(windows))return unavailable();
  if(!windows.length){
    if(!count(w.required)||w.required===0)return unavailable();
    return `<div class="panel"><b>Короткая история</b><p>Для трёх проверочных периодов нужно от ${esc(w.required)} свечей. Ниже доступна оценка на одном периоде.</p></div>`;
  }
  const keys=Object.keys(benches);
  const stats=[...keys,"stress","trend_stress"];
  // Match desk/evaluation.py: only alternative strategies can qualify, the
  // sampled periods are ordered and disjoint, and a hit requires a forecast.
  const forecast=w.calls===0?w.brier===null:Number.isFinite(w.brier)&&w.brier>=0&&w.brier<=1;
  // Same tolerance as desk/evaluation.greater; don't promote breakeven
  // noise or a drawdown indistinguishable from the configured cap.
  const close=(a,b)=>Number.isFinite(a)&&Number.isFinite(b)&&
    Math.abs(a-b)<=Math.max(1e-10,1e-12*Math.max(Math.abs(a),Math.abs(b)));
  const greater=(a,b)=>a>b&&!close(a,b);
  if(!Number.isFinite(maxDd)||maxDd<=0||maxDd>100||windows.length!==3||!Array.isArray(w.passes)||w.passes.length>2||
      !w.passes.every(k=>k==="filtered"||k==="trend")||new Set(w.passes).size!==w.passes.length||
      ![w.calls,w.hits,w.horizon,w.embargo].every(count)||w.hits>w.calls||w.horizon===0||!forecast||
      !stats.every(k=>{
        const t=w.totals?.[k];
        return Number.isFinite(t?.ret_pct)&&Number.isFinite(t.max_window_dd)&&t.max_window_dd>=0&&
          count(t.trades)&&count(t.profitable)&&t.profitable<=windows.length;
      })||
      !windows.every((f,i)=>stamp(f?.start)&&stamp(f.end)&&f.start<=f.end&&
        (!i||windows[i-1].end<f.start)&&stats.every(k=>Number.isFinite(f[k]?.ret_pct)&&count(f[k]?.trades)&&
          Number.isFinite(f[k]?.max_dd_pct)&&f[k].max_dd_pct>=0&&
          // Each window starts with cash only and closes every open position.
          // With zero completed trades its strategy equity is unchanged.
          (f[k].trades>0||(f[k].ret_pct===0&&f[k].max_dd_pct===0)))))
    return unavailable();

  // The producer aggregates independent windows, including zero floors for
  // wiped-out accounts. Verify the supplied totals before presenting a return
  // or qualification; never replace them with a new financial prediction.
  const aggregates=Object.fromEntries(stats.map(k=>{
    const runs=windows.map(f=>f[k]);
    return [k,{
      trades:runs.reduce((n,r)=>n+r.trades,0),
      profitable:runs.filter(r=>greater(r.ret_pct,0)).length,
      ret_pct:100*(runs.reduce((factor,r)=>factor*Math.max(0,1+r.ret_pct/100),1)-1),
      max_window_dd:Math.max(...runs.map(r=>r.max_dd_pct)),
    }];
  }));
  if(!stats.every(k=>{
    const t=w.totals[k], a=aggregates[k];
    return t.trades===a.trades&&t.profitable===a.profitable&&
      close(t.ret_pct,a.ret_pct)&&close(t.max_window_dd,a.max_window_dd);
  }))return unavailable();
  const qualified=[["filtered","stress"],["trend","trend_stress"]].filter(([k,stress])=>{
    const a=aggregates[k];
    return a.trades>=30&&greater(a.ret_pct,Math.max(0,aggregates.base.ret_pct))&&
      a.profitable>=2&&greater(aggregates[stress].ret_pct,0)&&
      windows.every(f=>f[k].trades>=5&&greater(maxDd,f[stress].max_dd_pct)&&greater(maxDd,f[k].max_dd_pct));
  }).map(([k])=>k);
  if(qualified.length!==w.passes.length||!qualified.every(k=>w.passes.includes(k)))return unavailable();

  const detail=r=>r.trades?pct(r.ret_pct)+" · "+r.trades+" сд.":"Нет сделок";
  const summary=w.passes.length?"На повторную проверку: "+w.passes.map(k=>benches[k]).join(", "):"Улучшение не подтверждено";
  const scale=Math.max(.01,...w.windows.flatMap(f=>keys.map(k=>Math.abs(f[k].ret_pct))));
  const visual=w.windows.map((f,i)=>`<div class="fold">
    <div class="columns">${keys.map(k=>{
      const v=f[k].ret_pct;
      return `<div class="column ${k}" title="${benches[k]} · ${f[k].trades?pct(v):"Нет сделок"}" style="height:${Math.abs(v)*49/scale}%;${v>=0?"bottom":"top"}:50%"></div>`
    }).join("")}</div><small>Период ${i+1}</small></div>`).join("");
  const rows=keys.map(k=>{
    const x=w.totals[k];
    return `<div class="strategyRow"><div><b><i class="${k}"></i>${benches[k]}</b><small>${x.trades} сделок · в плюс ${x.profitable} из 3</small></div>
      <span>${x.trades?num(x.max_window_dd)+"%":"—"}</span><b class="${tone(x.ret_pct)}">${x.trades?pct(x.ret_pct):"—"}</b></div>`;
  }).join("");
  const totalsMatch=windows.every(({forecast:f})=>count(f?.calls)&&count(f?.hits)&&f.hits<=f.calls)&&
    windows.reduce((n,f)=>n+f.forecast.calls,0)===w.calls&&
    windows.reduce((n,f)=>n+f.forecast.hits,0)===w.hits;
  // The backend divides the sum of per-window squared errors by the number
  // of forecasts. Allow only floating-point transport/summation noise.
  const scoreMatches=totalsMatch&&w.calls>0&&windows.every(({forecast:f})=>
    Number.isFinite(f.squared_error)&&f.squared_error>=0&&f.squared_error<=f.calls)&&
    Math.abs(windows.reduce((n,f)=>n+f.forecast.squared_error,0)/w.calls-w.brier)<=1e-12;
  const forecastDetail=!totalsMatch ? '<p>Итог по прогнозам не подтверждён данными периодов.</p>' :
    !w.calls ? '<p>В этих периодах не было прогнозов.</p>' :
      line("Достигли цели",w.hits+" из "+w.calls)+
      (scoreMatches ? line("Оценка Брайера",num(w.brier,3)) :
        '<p>Оценка точности не подтверждена данными периодов.</p>');
  return `<div class="panel walk">
    <div class="row"><h3>Проверка по периодам</h3><small>3 окна</small></div>
    <p>${summary}</p>
    <div class="folds">${visual}</div>
    <div><div class="strategyRow"><small>Стратегия</small><small>Просадка¹</small><small>Итог</small></div>${rows}</div>
    <small>¹ Максимум внутри одного периода. Итог с учётом комиссий и проскальзывания. Прочерк означает отсутствие сделок.</small>
    <details><summary>Сделки и расходы ×2</summary>
    ${w.windows.map((f,i)=>`<h3>${i+1} · ${labDate(f.start)} — ${labDate(f.end)}</h3>
       ${keys.map(k=>line(benches[k],detail(f[k]),f[k].trades?tone(f[k].ret_pct):"")).join("")}
       ${line("Отбор ×2",f.stress.trades?pct(f.stress.ret_pct):"Нет сделок")}${line("Тренд ×2",f.trend_stress.trades?pct(f.trend_stress.ret_pct):"Нет сделок")}`).join("")}
       <p>Перед каждым периодом фильтры отбираются заново. Пропускаем ${w.embargo} свечей между отбором и проверкой. Прогон начинается без позиций.</p>
    </details>
    <details><summary>Точность прогноза первой цели</summary>
       ${forecastDetail}
       <p>Как часто первая цель достигнута раньше стопа за ${w.horizon} свечи. Прогноз строится на частоте прошлых сигналов базовой стратегии. Чем ближе ошибка к нулю, тем лучше. Это отдельная проверка, прибыль сделок учитывается выше.</p>
    </details></div>`;
}
function showExperiments(data){
  // Saved history is scoped to the pair and interval of the current report.
  const previous=Array.isArray(data.previous)?data.previous.filter(x=>
    data.report&&x?.symbol===data.symbol&&x?.report?.interval===data.report.interval&&validLabReport(x)):[];
  const items=[data,...previous], root=$("labHistory");
  root.hidden=items.length<2;
  root.innerHTML=items.map((x,i)=>{
    // More than one report can have the same timestamp; the ordinal stays unique.
    const stamp=i?labDate(x.ts*1000,true):"";
    const label=i?`№${i+1} · ${stamp}`:"Последний";
    return `<button class="tag" data-report="${i}">${esc(label)}</button>`;
  }).join("");
  function show(i){select("data-report",String(i));report(items[i]);}
  root.querySelectorAll("button").forEach((b,i)=>b.onclick=()=>show(i));
  show(0);
}

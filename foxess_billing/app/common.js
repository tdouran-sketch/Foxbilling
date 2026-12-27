const $=s=>document.querySelector(s);
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const money=n=>(n<0?"-$":"$")+Math.abs(n).toFixed(2), kwh=n=>n.toFixed(1)+" kWh";
async function api(p,body){
  const r=await fetch(p,body&&{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  let j; try{j=await r.json()}catch(e){throw new Error(`The server was busy or took too long to answer (HTTP ${r.status}). It will try again at the next update.`)}
  if(!r.ok){const e=new Error(j.error||r.status); e.code=j.code; e.until=j.until; throw e}
  return j;
}
// FoxESS has used up the app's allowance of requests: say so in a few kind words instead of showing an error
const paused=e=>e&&e.code==="api_limit";
const pausedNote=e=>`<span class="hint">Paused. ${e.until?"New data from "+clockAt(new Date(e.until))+".":"Waiting for FoxESS."} See the note at the top of the page.</span>`;
function clockAt(d){
  const t=d.toLocaleTimeString("en-AU",{hour:"numeric",minute:"2-digit"}), n=new Date();
  const days=Math.round((new Date(d.getFullYear(),d.getMonth(),d.getDate())-new Date(n.getFullYear(),n.getMonth(),n.getDate()))/864e5);
  return days==0?t:days==1?"tomorrow "+t:d.toLocaleDateString("en-AU",{weekday:"short"})+" "+t;
}
function waitText(ms){
  const m=Math.max(1,Math.round(ms/60000)); if(m<90) return `about ${m} minute${m==1?"":"s"}`;
  const h=m/60; return `about ${Math.abs(h-Math.round(h))<.15||h>=3?Math.round(h):h.toFixed(1)} hours`;
}

// navigation, shared by every page. Settings and the bill overview are Home Assistant pages, so those links move
// Home Assistant itself to that page (this app is shown inside it) instead of opening a second copy in a pop-up.
(()=>{const n=$("#nav"); if(!n) return;
  n.innerHTML=`<a class="back" href="/energy-live/billing" target="_top">← Billing</a>`
    +[["/","Details"],["/status","Status"],["/all-settings/billing-settings","Settings"]]
    .map(([h,t],i)=>`<a href="${h}" ${i==0?"data-home":""} ${location.pathname==h?'aria-current="page"':""}${h.startsWith("/all-settings")?' target="_top"':""}>${t}</a>`).join("")
    +`<a id="bell" class="bell" data-tab="notifications" href="#notifications" aria-label="Notifications"><svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor" aria-hidden="true"><path d="M12 22a2.2 2.2 0 0 0 2.2-2.2h-4.4A2.2 2.2 0 0 0 12 22zm6.5-6.2V11a6.5 6.5 0 0 0-5-6.3V4a1.5 1.5 0 0 0-3 0v.7a6.5 6.5 0 0 0-5 6.3v4.8L4 17.8V19h16v-1.2z"/></svg><span id="bellN" hidden></span></a>`;})();
document.addEventListener("click",e=>{
  const a=e.target.closest&&e.target.closest('a[target="_top"]'); if(!a||!window.HA_WINDOW||e.metaKey||e.ctrlKey) return;
  const w=window.HA_WINDOW; e.preventDefault();
  w.history.pushState(null,"",a.getAttribute("href"));
  w.dispatchEvent(new w.CustomEvent("location-changed",{detail:{replace:false}}));
},true);
// the bell shows how many alerts are active (hidden when none); the dashboard also feeds it from its own refresh
function setBell(n,red){const b=$("#bellN"); if(!b) return; b.hidden=!n; b.textContent=n>99?"99+":n; b.className=red?"red":"";}
async function pollBell(){try{const a=await api("/api/alerts"); setBell(a.active.length,a.active.some(x=>x.level=="red"))}catch(e){}}
if($("#bell")){const home=$("#nav a[data-home]").getAttribute("href"); $("#bell").setAttribute("href",home+"#notifications"); pollBell(); setInterval(pollBell,60000)}

// ---- bill display, used for the period, today and a single calendar day ----
const st={bill:{data:null,sel:0,el:"#cards"},today:{data:null,sel:0,el:"#today"},day:{data:null,sel:0,el:"#daybill"}};
const row=(a,q="",r="",tot="",cls="")=>`<tr class="${cls}"><td>${a}</td><td>${q}</td><td>${r}</td><td>${tot}</td></tr>`;
const rows=(per,sign)=>Object.entries(per).map(([n,v])=>row(esc(n),kwh(v.kwh),v.rate!=null?v.rate+"c/kWh":"mixed rates",money(sign*v.cost))).join("");
const sumKwh=per=>Object.values(per).reduce((a,v)=>a+v.kwh,0);
const warn=(x,w,n)=>x.uncovered_kwh>0?`<p class="warn">${kwh(x.uncovered_kwh)} ${w} fall outside every ${n} rate of "${esc(x.name)}" and count as $0.</p>`:"";
function billFor(x,t,named){
  const hasFeed=Object.keys(x.feedin.periods).length>0;
  return `${named?`<h3>Bill: ${esc(x.name)}</h3>`:""}<table class="bill"><tr><th>Item</th><th>Quantity</th><th>Rate</th><th>Total</th></tr>
   ${row("<b>Usage</b>")}${rows(x.usage.periods,1)}${row("Usage total",kwh(sumKwh(x.usage.periods)),"",money(x.usage.cost),"sub")}
   ${hasFeed?row("<b>Feed-in</b>")+rows(x.feedin.periods,-1)+row("Feed-in total",kwh(sumKwh(x.feedin.periods)),"",money(-x.feedin.cost),"sub"):""}
   ${row("<b>Supply charge</b>")}${row("Daily supply",`${t.days} ${t.days==1?"day":"days"}`,`${t.supply_rate}c/day`,money(x.supply_cost),"sub")}
   ${t.gst_pct?row("GST on usage and supply","",`${t.gst_pct}%`,money(x.gst)):""}
   ${row("Grand total","","",money(x.total),"grand")}</table>${warn(x.usage,"imported","usage")}${warn(x.feedin,"exported","feed-in")}`;
}
function view(k){
  const s=st[k], b=s.data; if(!b) return "";
  const t=b.totals, plans=b.plans, sel=Math.min(s.sel,Math.max(plans.length-1,0));
  const head=`<p>${k=="bill"?`${t.days_with_data} of ${t.days} days with data. `:""}Solar (PV) ${kwh(t.solar)}, battery discharged ${kwh(t.bat_out||0)}, home use ${kwh(t.load)}, imported ${kwh(t.import)}, exported ${kwh(t.export)}.</p>`;
  if(!plans.length) return head+`<p>Add your rates in <a href="/all-settings/billing-settings" target="_top">Billing settings</a> to see a bill.</p>`;
  const cmp=plans.length>1?`<div style="overflow-x:auto"><table class="cmp"><tr><th>Tariff</th><th>Usage</th><th>Feed-in</th><th>Total</th><th></th></tr>
   ${plans.map((x,i)=>`<tr class="${i==0?"best":""}"><td>${esc(x.name)}</td><td>${money(x.usage.cost)}</td><td>${money(-x.feedin.cost)}</td><td>${money(x.total)}</td>
    <td><button data-sel="${k}:${i}" ${i==sel?"disabled":""}>View bill</button></td></tr>`).join("")}</table></div>
   <p class="hint">Cheapest first. Every total includes the same supply charge${t.gst_pct?" and GST":""}.</p>`:"";
  return head+cmp+billFor(plans[sel],t,plans.length>1);
}
function draw(k){const el=$(st[k].el); if(el) el.innerHTML=view(k)}
document.addEventListener("click",e=>{
  const d=e.target.dataset;
  if(d.sel!==undefined){const [k,i]=d.sel.split(":");st[k].sel=+i;draw(k)}
});

// ---- small shared helpers ----
const two=n=>String(n).padStart(2,"0");
const iso=(y,m,d)=>`${y}-${two(m+1)}-${two(d)}`;
const dur=h=>h>1?h.toFixed(2)+" hours":Math.round(h*60)+" minutes";
const stamp=d=>d.toLocaleString("en-AU",{weekday:"short",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit",hour12:false});
const dmy=s=>new Date(s+"T00:00").toLocaleDateString("en-AU",{day:"numeric",month:"short",year:"numeric"});

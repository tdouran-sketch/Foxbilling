// Follow the Home Assistant theme (colours, light or dark, corners, font). The app is shown inside Home Assistant, so it
// can read the theme from the page around it. Opened on its own it falls back to the colours in style.css.
(()=>{
  let ha=null;
  try{if(window.parent!==window&&window.parent.document.querySelector("home-assistant")) ha=window.parent}catch(e){}
  window.HA_WINDOW=ha; if(!ha) return;
  const root=document.documentElement;
  const COLOURS={"--bg":["--primary-background-color"],"--card":["--ha-card-background","--card-background-color"],
    "--ink":["--primary-text-color"],"--mute":["--secondary-text-color"],"--line":["--divider-color"],"--acc":["--primary-color"]};
  const isDark=cs=>{
    const h=ha.document.querySelector("home-assistant"), d=h&&h.hass&&h.hass.themes&&h.hass.themes.darkMode;
    return typeof d==="boolean"?d:ha.matchMedia("(prefers-color-scheme:dark)").matches;
  };
  let last="";
  const apply=()=>{
    try{
      const cs=ha.getComputedStyle(ha.document.documentElement), get=k=>cs.getPropertyValue(k).trim(), out={};
      for(const [mine,theirs] of Object.entries(COLOURS)){const v=theirs.map(get).find(x=>x&&CSS.supports("color",x)); if(v) out[mine]=v}
      const r=get("--ha-card-border-radius"); if(r&&CSS.supports("border-radius",r)) out["--rad"]=r;
      const f=get("--ha-font-family-body"); if(f) out["--font"]=f;
      const mode=isDark(cs)?"dark":"light", now=mode+JSON.stringify(out); if(now===last) return; last=now;
      for(const k of [...Object.keys(COLOURS),"--rad","--font"]) out[k]?root.style.setProperty(k,out[k]):root.style.removeProperty(k);
      root.dataset.mode=mode;
    }catch(e){}
  };
  apply(); setInterval(apply,3000);
})();

(()=>{'use strict';
  function tabs(selector, activate) {
    const controls = [...document.querySelectorAll(selector)];
    const select = (at, focus = false) => {
      controls.forEach((button, i) => {
        button.tabIndex = i === at ? 0 : -1;
        button.setAttribute("aria-selected", String(i === at));
        button.classList.toggle("active", i === at);
      });
      activate(controls[at], at);
      if (focus) controls[at].focus();
    };
    controls.forEach((button, i) => {
      button.addEventListener("click", () => select(i));
      button.addEventListener("keydown", (event) => {
        const destinations = {ArrowRight: (i + 1) % controls.length,
          ArrowLeft: (i + controls.length - 1) % controls.length, Home: 0, End: controls.length - 1};
        if (event.key in destinations) {
          event.preventDefault();
          select(destinations[event.key], true);
        }
      });
    });
    if (controls.length) select(0);
    return select;
  }


  const stages = [
    ["Classify", "Use a declared workload or infer it from request structure and prompt fingerprints. An optional configured classifier can handle abstentions.", ["Declared intent", "Local signals", "Optional classifier"]],
    ["Score", "Rank eligible model and backend pairs using estimated quality, cost, latency, migration cost and cache affinity. The gateway still enforces which deployments are allowed.", ["Eligible pairs", "Quality floor", "Cache economics"]],
    ["Decide", "Weigh the cost of moving a session against its expected remaining turns. Return a recommendation and cache tiers where the provider supports them.", ["Migration payback", "Session affinity", "Segment TTLs"]],
    ["Observe", "The gateway executes the request. In supported modes, a trusted host can report what actually served, so measured usage informs subsequent routing. A recommendation alone is not a delivery receipt.", ["Actual served pair", "Gateway telemetry", "Independent quality labels"]],
  ];
  let stage = 0;
  const selectStage = tabs(".pill-dot", (button, i) => {
    stage = i;
    const [title, description, facts] = stages[i];
    const get = (id) => document.getElementById(id);
    get("stage-plate").setAttribute("aria-labelledby", button.id);
    get("stage-count").textContent = `0${i + 1} / 04`;
    get("stage-title").textContent = title;
    get("stage-desc").textContent = description;
    get("stage-facts").replaceChildren(...facts.map((text) => {
      const li = document.createElement("li"); li.textContent = text; return li;
    }));
  });
  document.getElementById("stage-prev").addEventListener("click", () => selectStage((stage + 3) % 4));
  document.getElementById("stage-next").addEventListener("click", () => selectStage((stage + 1) % 4));


const $=(s,p=document)=>p.querySelector(s), $$=(s,p=document)=>[...p.querySelectorAll(s)];
const names={home:'Overview',playground:'Playground',quickstart:'Quickstart',integrations:'Integrations',reference:'Reference'};
const alias={top:'home',demo:'playground',mission:'home/plan',community:'home/community',why:'reference/why',signal:'reference/signal',cli:'reference/cli',concepts:'reference/concepts',policies:'reference/policies',packages:'reference/packages'};
function pageChange(focus=false){let path=location.hash.slice(1).replace(/^\//,'');if(Object.hasOwn(alias,path))path=alias[path];let [page,chapter]=path.split('/');if(!Object.hasOwn(names,page))page='home';
$$('[data-view]').forEach(v=>v.hidden=v.dataset.view!==page);$$('[data-dest]').forEach(a=>a.dataset.dest===page?a.setAttribute('aria-current','page'):a.removeAttribute('aria-current'));
const ref=$('[data-content="'+(['why','signal','concepts','policies','cli','packages','evidence'].includes(chapter)?chapter:'why')+'"]');
if(page==='reference'){$$('[data-content]').forEach(s=>s.hidden=s!==ref);$$('[data-ch]').forEach(a=>a.dataset.ch===ref.dataset.content?a.setAttribute('aria-current','location'):a.removeAttribute('aria-current'));}
const menu=$('.mobile-menu');menu.open=false;document.title='LLM Router | '+names[page]+(page==='reference'?' · '+ref.querySelector('h2').textContent:'');window.scrollTo(0,0);if(focus){const target=page==='reference'&&chapter?ref.querySelector('h2'):$('[data-view="'+page+'"] h1');target?.focus({preventScroll:true})}
if(page==='home'&&['community','plan'].includes(chapter)){requestAnimationFrame(()=>$(chapter==='community'?'#community':'.plan').scrollIntoView());window.addEventListener('load',()=>$(chapter==='community'?'#community':'.plan').scrollIntoView(),{once:true});}
}
window.addEventListener('hashchange',()=>pageChange(true));pageChange(false);
$('a.skip').addEventListener('click',e=>{e.preventDefault();$('#main').focus();});
const menu=$('.mobile-menu');document.addEventListener('click',e=>{if(!menu.contains(e.target))menu.open=false;});document.addEventListener('keydown',e=>{if(e.key==='Escape'&&menu.open){menu.open=false;menu.querySelector('summary').focus();}});
$$('.switch').forEach(w=>{const controls=$$('button',w);function choose(i,focus=false){controls.forEach((b,j)=>{b.tabIndex=i===j?0:-1;b.setAttribute('aria-selected',String(i===j));$('#qp-'+b.dataset.panel).hidden=i!==j});if(focus)controls[i].focus()}controls.forEach((b,i)=>{b.addEventListener('click',()=>choose(i));b.addEventListener('keydown',e=>{let idx=({ArrowLeft:(i-1+controls.length)%controls.length,ArrowRight:(i+1)%controls.length,Home:0,End:controls.length-1})[e.key];if(idx!==undefined){e.preventDefault();choose(idx,true)}})})});
$$('button[data-copy],button[data-clip]').forEach(b=>{let timer;const label=b.querySelector('span')||b,base=label.textContent; b.addEventListener('click',async()=>{let str=b.dataset.copy??document.getElementById(b.dataset.clip).textContent;let ok=false;try{await navigator.clipboard.writeText(str);ok=true}catch{let t=document.createElement('textarea');t.value=str;t.style.cssText='position:fixed;top:0;left:-9000px';document.body.append(t);t.select();try{ok=document.execCommand('copy')}catch{}t.remove();b.focus()}label.textContent=ok?'Copied':'Select code';if(!ok){let code=b.dataset.clip?document.getElementById(b.dataset.clip):b.parentElement.querySelector('code');if(code){let r=document.createRange();r.selectNodeContents(code);let sel=window.getSelection();sel.removeAllRanges();sel.addRange(r)}}clearTimeout(timer);timer=setTimeout(()=>label.textContent=base,1400)})});
const search=$('#docsearch');const resetSearch=()=>{const q=search.value.trim().toLowerCase();let count=0;$$('[data-ch]').forEach(a=>{const c=$('[data-content="'+a.dataset.ch+'"]');a.hidden=!!q&&!c.textContent.toLowerCase().includes(q);if(!a.hidden)count++});$('#searchstatus').textContent=q?(count?count+' matching chapter'+(count===1?'':'s'):'No matching chapters. Try “cache” or “CLI”.'):''};
search.addEventListener('input',resetSearch);search.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('[data-ch]:not([hidden])')?.click()}if(e.key==='Escape'){search.value='';resetSearch()}});$$('[data-ch]').forEach(a=>a.addEventListener('click',()=>{search.value='';resetSearch()}));
})();

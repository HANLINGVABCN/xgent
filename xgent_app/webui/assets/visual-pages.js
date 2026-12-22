/* Progressive reply pages. Each fence completes independently of its reply. */
const instances=new Set();
const modalBackStack=[];
let modalBackSeq=0,modalBackPending=0;
function pushFullscreenModal(closeFn){
  const id='xgent-modal-'+(++modalBackSeq);
  modalBackStack.push({id,close:closeFn});
  try{
    const baseState=history.state&&typeof history.state==='object'?{...history.state}:{};
    history.pushState({...baseState,xgentVisualModal:id},'',location.href);
  }catch{}
  return id;
}
function releaseFullscreenModal(id,popHistory=true){
  if(!id)return;
  const idx=modalBackStack.findIndex(item=>item.id===id);
  if(idx>=0)modalBackStack.splice(idx,1);
  if(popHistory){
    try{
      if(history.state&&history.state.xgentVisualModal===id){
        modalBackPending++;
        history.back();
      }
    }catch{}
  }
}
window.addEventListener('popstate',()=>{
  if(modalBackPending>0){modalBackPending--;return;}
  if(!modalBackStack.length)return;
  const activeId=history.state&&typeof history.state==='object'?history.state.xgentVisualModal:null;
  while(modalBackStack.length&&modalBackStack[modalBackStack.length-1].id!==activeId){
    const top=modalBackStack.pop();
    try{top.close(true);}catch{}
  }
},true);
window.__xgentFullscreenBack={push:pushFullscreenModal,release:releaseFullscreenModal};
const csp="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'";
const esc=value=>String(value).replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const base='<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="'+esc(csp)+'"><style>html,body{margin:0;min-height:0;box-sizing:border-box}body{font-family:system-ui,sans-serif}html[data-xgent-graphic],html[data-xgent-graphic] body{width:100%!important;height:100%!important;min-height:0!important;margin:0!important;padding:0!important;overflow:hidden!important}html[data-xgent-graphic] body>svg{display:block;width:100%!important;height:100%!important;max-width:none!important;max-height:none!important}html[data-xgent-embedded] svg[data-xgent-canvas]{display:block;width:100%!important;height:auto!important;max-width:100%!important}</style>';
const compactStyle='<style>html[data-xgent-card],html[data-xgent-card] body{height:auto!important;min-height:0!important;max-height:none!important;overflow:hidden!important;scrollbar-gutter:auto!important}</style>';
const icon=path=>'<svg class="icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="'+path+'"/></svg>';
const codeIcon=icon('M8 6 2 12l6 6m8-12 6 6-6 6');
const previewIcon='<svg class="icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 12s3.5-6.5 9.5-6.5S21.5 12 21.5 12s-3.5 6.5-9.5 6.5S2.5 12 2.5 12Z"/><circle cx="12" cy="12" r="2.7"/></svg>';
const copyIcon='<svg class="icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9.2" y="9.2" width="11.3" height="11.3" rx="2.8"/><path d="M5.6 14.8H5a2.5 2.5 0 0 1-2.5-2.5V5a2.5 2.5 0 0 1 2.5-2.5h7.3A2.5 2.5 0 0 1 14.8 5v.6"/></svg>';
const checkIcon=icon('m5 12.6 4.6 4.6L19 6.6');
const wrapIcon=icon('M4 6h16M4 12h13a3 3 0 0 1 0 6H11m2-3-3 3 3 3M4 18h3');
const downloadIcon=icon('M12 4.8v14.4M6 13.2l6 6 6-6');
const expandIcon=icon('M5 19 19 5M5 13v6h6M13 5h6v6');
const collapseIcon=icon('m5 19 6-6M5 13h6v6m8-14-6 6M13 5v6h6');
const resetIcon=icon('M3 10a9 9 0 1 1 2 8M3 4v6h6');

function highlightMarkup(source){
  const src=String(source||'');
  if(src.length>30000)return esc(src);
  const re=/(<!--[\s\S]*?-->)|(<\/?[A-Za-z][A-Za-z0-9:-]*)(\s[^>]*?)?(\/?>)/g;
  let out='',last=0,m;
  while((m=re.exec(src))!==null){
    out+=esc(src.slice(last,m.index));
    if(m[1]){
      out+='<span class="vp-hl-cmt">'+esc(m[1])+'</span>';
    }else{
      out+='<span class="vp-hl-tag">'+esc(m[2])+'</span>';
      if(m[3]){
        const attrs=m[3];
        const attrRe=/([A-Za-z_:][A-Za-z0-9_.:-]*)(\s*=\s*)("[^"]*"|'[^']*'|[^\s"'=<>`]+)/g;
        let aOut='',aLast=0,am;
        while((am=attrRe.exec(attrs))!==null){
          aOut+=esc(attrs.slice(aLast,am.index));
          aOut+='<span class="vp-hl-attr">'+esc(am[1])+'</span>'+esc(am[2])+'<span class="vp-hl-str">'+esc(am[3])+'</span>';
          aLast=am.index+am[0].length;
        }
        out+=aOut+esc(attrs.slice(aLast));
      }
      out+='<span class="vp-hl-tag">'+esc(m[4])+'</span>';
    }
    last=m.index+m[0].length;
  }
  return out+esc(src.slice(last));
}
function requested(recordId,index=0){const params=new URLSearchParams(location.hash.split('?')[1]||'');return params.get('visual')===String(recordId)&&params.get('visual_full')==='1'&&Number(params.get('visual_index')||0)===index;}

// Runs in the opaque-origin frame. Draft updates keep existing SVG nodes and
// CSS animations alive; unfinished scripts and event handlers remain inert.
function drawingSize(source,format){
  // The SVG header is available before its children or closing tag arrive.
  // Percentages have no intrinsic size; viewBox supplies the canvas ratio.
  if(format!=='svg'&&!/^\s*(?:<\?xml[^>]*>\s*)?<svg\b/i.test(source||''))return null;
  const header=/<svg\b([^>]*)(?:>|$)/i.exec(source||'');if(!header)return null;
  const svg=new DOMParser().parseFromString('<svg'+header[1]+'></svg>','text/html').querySelector('svg');
  if(!svg)return null;
  const number=value=>/^\s*(?:\d+(?:\.\d*)?|\.\d+)(?:px)?\s*$/i.test(value||'')&&Number.parseFloat(value)>0?Number.parseFloat(value):null;
  const box=(svg.getAttribute('viewBox')||'').trim().split(/[\s,]+/).map(Number);
  const ratio=box.length===4&&box.every(Number.isFinite)&&box[2]>0&&box[3]>0?box[2]/box[3]:null;
  let width=number(svg.getAttribute('width')),height=number(svg.getAttribute('height'));
  if(!width&&!height&&ratio){width=box[2];height=box[3];}
  else if(!height&&width&&ratio)height=width/ratio;
  else if(!width&&height&&ratio)width=height*ratio;
  if(!width||!height||!Number.isFinite(width+height))return null;
  const normalize=Math.min(1,100000/Math.max(width,height));return {width:width*normalize,height:height*normalize};
}

function pageRuntime(token,draft){
  let queued=false,lastSize='',observed=new Set(),compactRoot=null,compactWidth=0,compactViewport=0,compactSignature='';
  const observer=new ResizeObserver(schedule);
  function schedule(){if(!queued){queued=true;requestAnimationFrame(report);}}
  function report(){
    queued=false;const vw=Math.max(document.documentElement.clientWidth||0,innerWidth||0);if(!document.body||!document.body.getClientRects().length||vw<=0||(!document.documentElement.hasAttribute('data-xgent-graphic')&&!compactWidth&&vw<200))return;
    const body=document.body,children=Array.from(body.children).filter(node=>!['SCRIPT','STYLE','LINK','META','TITLE','BASE','TEMPLATE'].includes(node.tagName)&&node.getClientRects().length);
    // Floating decorations belong to the scene, not its layout. Confetti and
    // hearts are frequently appended directly to body after the card is ready.
    // Keep them running, while measuring only the actual content roots.
    const content=children.filter(node=>{const css=getComputedStyle(node);
      if(!['absolute','fixed'].includes(css.position)||css.pointerEvents!=='none')return true;
      // A pointer-transparent wrapper may still contain interactive controls.
      return Array.from(node.querySelectorAll('a[href],button,input,select,textarea,[tabindex],[role="button"],[onclick]'))
        .some(control=>control.getClientRects().length&&getComputedStyle(control).pointerEvents!=='none');
    });
    // Observe content as well as body: fixed-height pages can have overflowing
    // children, while compact cards need both their width and height measured.
    const next=new Set([body,...content.slice(0,32)]);
    for(const node of observed)if(!next.has(node))observer.unobserve(node);
    for(const node of next)if(!observed.has(node))observer.observe(node);observed=next;
    const style=getComputedStyle(body),paddingX=parseFloat(style.paddingLeft)+parseFloat(style.paddingRight),paddingY=parseFloat(style.paddingTop)+parseFloat(style.paddingBottom);
    let width=document.documentElement.clientWidth,height=Math.max(body.getBoundingClientRect().height,body.scrollHeight),compact=false,drawing=null;
    if(content.length>1&&content.length<=8&&style.display==='flex'&&style.flexDirection==='column'){
      const roots=content.map(node=>({node,css:getComputedStyle(node),rect:node.getBoundingClientRect()}));
      const bounded=roots.every(({css})=>Number.isFinite(parseFloat(css.maxWidth))&&!['absolute','fixed'].includes(css.position));
      const picture=roots.some(({node,css})=>node.matches('svg,canvas,img')||node.querySelector('svg,canvas,img')||css.aspectRatio!=='auto');
      if(bounded&&picture){
        const px=value=>parseFloat(value)||0;
        const measured=Math.max(...roots.map(({css,rect})=>rect.width+px(css.marginLeft)+px(css.marginRight)))+paddingX;
        const signature=roots.map(({node})=>[node.style.maxWidth,node.style.minWidth,node.style.width].join(':')).join('|')+':'+paddingX;
        if(compactRoot!==body||signature!==compactSignature){compactWidth=0;compactSignature=signature;}
        if(!compactWidth)compactWidth=measured;
        width=compactWidth;compact=true;compactRoot=body;
        height=roots.reduce((total,{node,css,rect})=>total+(node.offsetHeight||rect.height)+px(css.marginTop)+px(css.marginBottom),paddingY)
          +px(style.rowGap)*(roots.length-1);
      }
    }
    if(content.length===1){const child=content[0],rect=child.getBoundingClientRect(),css=getComputedStyle(child);
      if(!child.getClientRects().length||rect.width<=0)return;
      const px=value=>parseFloat(value)||0;
      const marginX=px(css.marginLeft)+px(css.marginRight),marginY=px(css.marginTop)+px(css.marginBottom);
      const measured=rect.width+paddingX+marginX;
      const bounded=Number.isFinite(parseFloat(css.maxWidth))||/^\s*[\d.]+px\s*$/.test(child.style.width);
      if(measured>0&&(bounded||Math.abs(measured-width)>2||compactRoot===child)){
        // Computed vw/% sizes change when our own iframe changes. Only source
        // declarations may invalidate a pinned width, never their pixel result.
        const signature=[child.style.maxWidth,child.style.minWidth,child.style.width,paddingX,marginX].join(':');
        if(compactRoot!==child||signature!==compactSignature){compactWidth=0;compactViewport=0;compactSignature=signature;}
        // A scrollbar or reserved gutter is not a smaller design canvas. Pin
        // the first natural width; later height changes must never deduct it,
        // unless the viewport itself widened from an earlier narrower layout.
        const gutter=Math.max(0,Math.min(64,innerWidth-document.documentElement.offsetWidth));
        if(!compactWidth||((draft||vw>compactViewport+4)&&measured>compactWidth)){compactWidth=measured+(measured>=document.documentElement.offsetWidth-2?gutter:0);compactViewport=vw;}
        width=compactWidth;compact=true;compactRoot=child;
        // A 100vh centered body is viewport filler, not the card's canvas.
        // Size from the complete card and its real outer spacing instead.
        height=(child.offsetHeight||rect.height)+paddingY+marginY;
      }else{compactRoot=null;compactWidth=0;compactViewport=0;}
      if(!compact)height=Math.max(height,rect.height+paddingY+marginY);
      const svgs=child.tagName.toLowerCase()==='svg'?[child]:Array.from(child.querySelectorAll('svg'));
      if(svgs.length===1&&child.textContent.trim()===svgs[0].textContent.trim()&&!child.matches('button,a')){
        const svg=svgs[0],box=svg.viewBox?.baseVal;
        if(box?.width>0&&box.height>0){
          const embedded=child!==svg;
          const extraX=embedded?px(css.paddingLeft)+px(css.paddingRight)+px(css.borderLeftWidth)+px(css.borderRightWidth)+paddingX+marginX:0;
          const extraY=embedded?px(css.paddingTop)+px(css.paddingBottom)+px(css.borderTopWidth)+px(css.borderBottomWidth)+paddingY+marginY:0;
          const naturalWidth=embedded?(compactWidth||rect.width+paddingX+marginX):box.width;
          drawing={width:naturalWidth,height:(naturalWidth-extraX)*box.height/box.width+extraY,embedded};
          svg.setAttribute('data-xgent-canvas','');
        }
      }
    }
    const rootStyle=getComputedStyle(document.documentElement);
    const viewportPage=!compact&&!drawing&&['hidden','clip'].includes(style.overflowY)&&
      (['hidden','clip'].includes(rootStyle.overflowY)||body.getBoundingClientRect().height>=innerHeight-2)&&
      children.some(node=>node.tagName==='CANVAS'||['absolute','fixed'].includes(getComputedStyle(node).position)&&node.getBoundingClientRect().height>=innerHeight-2);
    let minHeight=0;
    if(viewportPage){
      // Full-window games use absolute overlays: body height cannot reveal a
      // clipped centered menu. Measure its visible contents before fitting.
      for(const container of children){const css=getComputedStyle(container);if(css.display!=='flex'||css.flexDirection!=='column'||!container.getClientRects().length)continue;
        const visible=Array.from(container.children).filter(node=>node.getClientRects().length);
        const occupied=visible.reduce((sum,node)=>{const rect=node.getBoundingClientRect(),s=getComputedStyle(node);return sum+rect.height+(parseFloat(s.marginTop)||0)+(parseFloat(s.marginBottom)||0);},0);
        minHeight=Math.max(minHeight,occupied+(parseFloat(css.rowGap)||0)*Math.max(0,visible.length-1)+(parseFloat(css.paddingTop)||0)+(parseFloat(css.paddingBottom)||0));
      }
    }
    if(document.documentElement.hasAttribute('data-xgent-graphic')){width=document.documentElement.clientWidth;height=innerHeight;compact=false;}
    const size=JSON.stringify([Math.ceil(width),Math.ceil(height),compact,drawing,viewportPage,Math.ceil(minHeight),Math.round(vw)]);
    if(size!==lastSize){lastSize=size;parent.postMessage({type:'xgent-visual-size',token,width:Math.ceil(width),height:Math.ceil(height),compact,drawing,viewportPage,minHeight:Math.ceil(minHeight),viewportWidth:Math.round(vw)},'*');}
  }
  function layout(data){
    document.documentElement.toggleAttribute('data-xgent-graphic',!!data.graphic);
    document.documentElement.toggleAttribute('data-xgent-embedded',!!data.embedded);
    document.documentElement.toggleAttribute('data-xgent-card',!!data.compact);
    // A fitted root can fill its own viewport exactly. Keep its identity during
    // reset, otherwise it is mistaken for a long page before re-measurement.
    if(data.reset){compactWidth=0;compactViewport=0;compactSignature='';lastSize='';}schedule();
  }
  function attrs(target,source){
    for(const attr of Array.from(target.attributes))if(!source.hasAttribute(attr.name))target.removeAttribute(attr.name);
    for(const attr of source.attributes)if(target.getAttribute(attr.name)!==attr.value)target.setAttribute(attr.name,attr.value);
  }
  function patch(target,source){
    for(let i=0;i<source.childNodes.length;i++){
      const next=source.childNodes[i];let old=target.childNodes[i];
      if(!old){target.append(next.cloneNode(true));continue;}
      if(old.nodeType!==next.nodeType||old.nodeName!==next.nodeName){target.replaceChild(next.cloneNode(true),old);continue;}
      if(next.nodeType===1){attrs(old,next);patch(old,next);}
      else if(old.nodeValue!==next.nodeValue)old.nodeValue=next.nodeValue;
    }
    while(target.childNodes.length>source.childNodes.length)target.lastChild.remove();
  }
  const styles=document.createElement('div');styles.hidden=true;document.head.append(styles);
  addEventListener('message',event=>{
    const data=event.data;if(event.source!==parent||data?.token!==token)return;
    if(data.type==='xgent-visual-layout'){layout(data);return;}
    if(!draft||data.type!=='xgent-visual-draft'||typeof data.source!=='string'||data.source.length>262144)return;
    const parsed=new DOMParser().parseFromString(data.source,'text/html');
    parsed.querySelectorAll('script,iframe,object,embed,base,link,meta').forEach(node=>node.remove());
    parsed.querySelectorAll('*').forEach(node=>{for(const attr of Array.from(node.attributes))if(/^on/i.test(attr.name)||/^\s*javascript:/i.test(attr.value))node.removeAttribute(attr.name);});
    const head=document.createElement('div');for(const style of parsed.head.querySelectorAll('style'))head.append(style.cloneNode(true));
    if(head.innerHTML!==styles.innerHTML){compactWidth=0;compactViewport=0;compactSignature='';lastSize='';}
    patch(styles,head);
    attrs(document.body,parsed.body);patch(document.body,parsed.body);schedule();
    parent.postMessage({type:'xgent-visual-painted',token,visible:!!document.body.querySelector('svg,canvas,img,article,main,section,div,button,h1,p')||!!document.body.textContent.trim()},'*');
  });
  addEventListener('resize',schedule);
  if(document.body)schedule();else addEventListener('DOMContentLoaded',schedule,{once:true});
  parent.postMessage({type:draft?'xgent-visual-draft-ready':'xgent-visual-ready',token},'*');
}

export function syncVisualPage(entry,descriptor,recordId,mount=entry.body){
  if(!descriptor||descriptor.version!==2)return;
  if(entry.visualPage){entry.visualPage.update(descriptor,recordId);return;}
  const pending=mount.querySelector('.visual-page-loading');
  const card=pending||document.createElement('section');card.className='visual-page visual-page-loading';card.setAttribute('aria-busy','true');
  const bar=document.createElement('header'),title=document.createElement('strong'),controls=document.createElement('div');
  controls.className='visual-page-actions';
  const identity=document.createElement('span');identity.className='visual-page-identity';
  identity.append(title);bar.append(identity,controls);
  const zoomGroup=document.createElement('span');zoomGroup.className='visual-zoom-group';zoomGroup.hidden=true;
  const zoomOut=document.createElement('button');zoomOut.type='button';zoomOut.className='vp-btn vp-zoom-btn';zoomOut.textContent='−';zoomOut.title='缩小';zoomOut.setAttribute('aria-label','缩小');
  const zoomReset=document.createElement('button');zoomReset.type='button';zoomReset.className='vp-btn vp-zoom-reset';zoomReset.textContent='100%';zoomReset.title='重置缩放';zoomReset.setAttribute('aria-label','重置缩放');
  const zoomIn=document.createElement('button');zoomIn.type='button';zoomIn.className='vp-btn vp-zoom-btn';zoomIn.textContent='+';zoomIn.title='放大';zoomIn.setAttribute('aria-label','放大');
  zoomGroup.append(zoomOut,zoomReset,zoomIn);
  const wrapBtn=document.createElement('button');wrapBtn.type='button';wrapBtn.className='vp-btn vp-wrap';wrapBtn.innerHTML=wrapIcon+'<span>换行</span>';wrapBtn.title='切换自动换行';wrapBtn.setAttribute('aria-label','自动换行');wrapBtn.hidden=true;
  const copy=document.createElement('button');copy.type='button';copy.className='vp-btn vp-copy';copy.innerHTML=copyIcon+'<span>复制</span>';copy.title='复制源码';copy.setAttribute('aria-label','复制');
  const download=document.createElement('a');download.className='vp-btn vp-download';download.innerHTML=downloadIcon+'<span>下载</span>';download.title='下载';download.setAttribute('aria-label','下载');download.download='';
  const sourceToggle=document.createElement('button');sourceToggle.type='button';sourceToggle.className='vp-btn vp-source';sourceToggle.innerHTML=codeIcon+'<span>源码</span>';sourceToggle.title='源码';sourceToggle.setAttribute('aria-label','源码');sourceToggle.setAttribute('aria-pressed','false');
  const resetSize=document.createElement('button');resetSize.type='button';resetSize.className='vp-btn visual-page-icon vp-reset';resetSize.innerHTML=resetIcon;resetSize.title='恢复自动大小';resetSize.setAttribute('aria-label','恢复自动大小');resetSize.hidden=true;
  const retry=document.createElement('button');retry.type='button';retry.className='vp-btn vp-retry';retry.textContent='重新加载';retry.hidden=true;
  const expand=document.createElement('button');expand.type='button';expand.className='vp-btn vp-expand';expand.innerHTML=expandIcon+'<span>展开</span>';expand.title='展开页面';expand.setAttribute('aria-label','展开页面');expand.setAttribute('aria-expanded','false');
  controls.append(zoomGroup,wrapBtn,copy,download,sourceToggle,retry,resetSize,expand);
  const status=document.createElement('span');status.className='visual-page-phase';identity.append(status);
  const viewport=pending?.querySelector('.visual-page-viewport')||document.createElement('div');viewport.className='visual-page-viewport';
  viewport.style.height='160px';
  const skeleton=viewport.querySelector('.visual-page-skeleton')||document.createElement('div');skeleton.className='visual-page-skeleton';skeleton.setAttribute('aria-hidden','true');
  if(!skeleton.children.length)skeleton.innerHTML='<span></span><span></span><span></span>';
  const sourceView=document.createElement('pre');sourceView.className='visual-page-source';sourceView.dataset.enhanced='1';sourceView.hidden=true;const code=document.createElement('code'),sourceText=document.createTextNode('');code.append(sourceText);sourceView.append(code);
  const panLayer=document.createElement('div');panLayer.className='visual-svg-pan-layer';panLayer.hidden=true;panLayer.title='滚轮缩放，拖拽平移，双击重置 100%';
  let frame=document.createElement('iframe');frame.className='visual-page-frame';frame.setAttribute('sandbox','allow-scripts');frame.referrerPolicy='no-referrer';
  const resize=document.createElement('div');resize.className='visual-page-resize';resize.setAttribute('role','separator');resize.setAttribute('aria-orientation','vertical');resize.tabIndex=0;resize.title='按住右侧边缘拖拽等比例调整大小，双击恢复自动大小';resize.setAttribute('aria-label','拖拽等比例调整页面大小');
  viewport.replaceChildren(frame,panLayer,skeleton,sourceView);card.replaceChildren(bar,viewport,resize);if(!pending)mount.replaceChildren(card);
  let controller,token='',revision=0,expanded=false,previousFocus,sourceMode=false,modalHistoryId=null;
  let current,owner=recordId,source=null,complete=false,draftReady=false,draftStarted=false,timer,blobUrl,destroyed=false,renderedSource=null,downloadKey;
  let sourcePaint=0,sourceScroll=0,sourceAtEnd=true,autoScrollTop=null,printedSource='',highlightedSource=null,sentDraft=null,draftInFlight=false,copyTimer=null;
  let graphic=null,declaredGraphic=null,viewportPage=false,stageMinHeight=0,contentWidth=null,contentHeight=160,compactPage=false,layoutWidth=560,layoutHeight=200,layoutQueued=false,lastLayout='',measured=false,completeMeasured=false,resetMeasure=false;
  let manualSize=null,sizeKey='',drag=null,lockedScale=null,lockedWidthLimit=0,lockedHeightFloor=0;
  let svgZoom=1,svgPanX=0,svgPanY=0,panDrag=null;
  const isZoomableSvg=()=>current?.format==='svg';
  function applySvgZoom(){
    const canSvg=!sourceMode&&isZoomableSvg();
    const active=expanded&&canSvg;
    const inlineClick=!expanded&&canSvg&&complete;
    zoomGroup.hidden=!active;
    panLayer.hidden=!(active||inlineClick);
    panLayer.classList.toggle('is-zoom-in',inlineClick);
    panLayer.title=inlineClick?'点击展开大图':'滚轮缩放，拖拽平移，双击重置 100%';
    zoomReset.textContent=Math.round(svgZoom*100)+'%';
    for(const child of viewport.querySelectorAll('iframe')){
      child.style.setProperty('--visual-zoom',active?String(svgZoom):'1');
      child.style.setProperty('--visual-pan-x',active?svgPanX+'px':'0px');
      child.style.setProperty('--visual-pan-y',active?svgPanY+'px':'0px');
    }
  }
  function resetSvgZoom(){svgZoom=1;svgPanX=0;svgPanY=0;applySvgZoom();}
  function setSvgZoom(next){svgZoom=Math.max(.3,Math.min(4,Math.round(next*100)/100));applySvgZoom();}
  zoomIn.onclick=()=>setSvgZoom(svgZoom+.25);
  zoomOut.onclick=()=>setSvgZoom(svgZoom-.25);
  zoomReset.onclick=resetSvgZoom;
  panLayer.addEventListener('click',()=>{if(!expanded&&!sourceMode&&isZoomableSvg()&&complete)setExpanded(true);});
  panLayer.addEventListener('wheel',event=>{if(!expanded||sourceMode||!isZoomableSvg())return;event.preventDefault();setSvgZoom(svgZoom+(event.deltaY<0?.15:-.15));},{passive:false});
  panLayer.addEventListener('pointerdown',event=>{if(event.button!==0||!expanded||sourceMode||!isZoomableSvg())return;event.preventDefault();panDrag={id:event.pointerId,x:event.clientX-svgPanX,y:event.clientY-svgPanY};panLayer.classList.add('dragging');panLayer.setPointerCapture(event.pointerId);});
  panLayer.addEventListener('pointermove',event=>{if(!panDrag||event.pointerId!==panDrag.id)return;svgPanX=event.clientX-panDrag.x;svgPanY=event.clientY-panDrag.y;applySvgZoom();});
  const endPan=event=>{if(!panDrag||event.pointerId!==panDrag.id)return;panDrag=null;panLayer.classList.remove('dragging');if(panLayer.hasPointerCapture(event.pointerId))panLayer.releasePointerCapture(event.pointerId);};
  panLayer.addEventListener('pointerup',endPan);panLayer.addEventListener('pointercancel',endPan);panLayer.addEventListener('lostpointercapture',endPan);
  panLayer.addEventListener('dblclick',()=>{if(expanded)resetSvgZoom();});
  const area=card.closest('#log'),host=card.closest('.body')||mount;
  function readSizes(){try{const value=JSON.parse(localStorage.getItem('xgent-visual-sizes')||'{}');return value&&typeof value==='object'&&!Array.isArray(value)?value:{};}catch{return {};}}
  function syncSizeKey(){
    const row=card.closest('[data-record-id]'),cid=row?.dataset.presentationConversationId||new URLSearchParams(location.hash.split('?')[1]||'').get('conversation');
    if(!cid||owner==null)return;
    const next=cid+':'+owner+':'+(current?.index||0);if(next===sizeKey)return;
    sizeKey=next;
    if(manualSize){saveSize();return;}
    const stored=readSizes()[sizeKey];
    if(stored&&['width','logicalWidth','logicalHeight'].every(key=>Number.isFinite(stored[key])&&stored[key]>0&&stored[key]<=100000))manualSize=stored;
  }
  function saveSize(){
    if(!sizeKey)return;try{
      const values=readSizes();delete values[sizeKey];if(manualSize)values[sizeKey]=manualSize;
      for(const key of Object.keys(values).slice(0,-200))delete values[key];
      localStorage.setItem('xgent-visual-sizes',JSON.stringify(values));
    }catch{}
  }
  function resetSizing(){
    manualSize=null;lockedScale=null;lockedWidthLimit=0;lockedHeightFloor=0;saveSize();
    // Keep the last complete canvas while refreshing its natural size. A new
    // 160px placeholder would briefly clip a live page during reset/re-measure.
    if(!graphic&&!viewportPage){resetMeasure=true;lastLayout='';}
    scheduleLayout();
  }
  function scheduleLayout(){if(!layoutQueued){layoutQueued=true;requestAnimationFrame(applyLayout);}}
  function applyLayout(){
    layoutQueued=false;if(destroyed||!card.isConnected||!card.getClientRects().length)return;
    const availableWidth=Math.max(1,host.clientWidth||mount.clientWidth||320);
    const sideSpace=0;
    const readingHeight=area?.clientHeight||innerHeight;
    const widthLimit=expanded?Math.max(1,card.clientWidth-2):Math.max(1,availableWidth-sideSpace-2);
    const maxHeight=Math.max(96,Math.min(540,readingHeight*.75));
    const cardMaxHeight=Math.max(96,Math.min(760,Math.max(680,readingHeight*.92)));
    const svgAreaBudget=Math.max(widthLimit*widthLimit*.36,Math.min(widthLimit,320)*Math.min(widthLimit,320)*.72);
    const htmlAreaBudget=Math.max(widthLimit*widthLimit*.76,widthLimit*Math.min(widthLimit*1.15,520));
    syncSizeKey();
    if(complete&&completeMeasured&&compactPage&&!graphic&&!viewportPage&&!sourceMode&&!expanded){
      if(!lockedHeightFloor||contentHeight>lockedHeightFloor||lockedHeightFloor-contentHeight>96){
        lockedHeightFloor=contentHeight;
      }
    }
    const stableHeight=(complete&&completeMeasured&&compactPage&&!graphic&&!viewportPage&&!expanded&&lockedHeightFloor>0)
      ?Math.max(contentHeight,lockedHeightFloor)
      :contentHeight;
    if(manualSize&&!sourceMode&&compactPage&&!graphic&&!viewportPage&&contentWidth&&
       (Math.abs(manualSize.logicalWidth-contentWidth)>1||Math.abs(manualSize.logicalHeight-stableHeight)>1)){
      // Old versions remembered an already clipped iframe as its logical size.
      // Keep the user's displayed width, but fit the complete measured canvas.
      manualSize={...manualSize,logicalWidth:contentWidth,logicalHeight:stableHeight};saveSize();
    }
    const previewHeightLimit=(compactPage||viewportPage||graphic)?cardMaxHeight:maxHeight;
    const heightLimit=expanded?Math.max(1,card.clientHeight-bar.offsetHeight):manualSize&&!sourceMode?Math.max(96,readingHeight-40,cardMaxHeight,Math.round(widthLimit*1.45)):previewHeightLimit;
    const preferred=1;
    const fitArea=(w,h,budget,maxScale)=>expanded
      ?Math.min(maxScale,widthLimit/w,heightLimit/h)
      :Math.min(maxScale,Math.sqrt(budget/Math.max(1,w*h)),widthLimit/w,heightLimit/h);
    let scale=preferred,displayWidth,displayHeight;
    if(!measured&&!graphic&&!viewportPage&&!sourceMode){
      // Measure the source at a stable CSS viewport before applying saved
      // display preferences, including old narrow/corrupted logical sizes.
      layoutWidth=Math.min(current?.width||800,1600);layoutHeight=current?.height||200;
      scale=fitArea(layoutWidth,layoutHeight,htmlAreaBudget,1);
      displayWidth=layoutWidth*scale;displayHeight=layoutHeight*scale;
    }else if(manualSize&&!sourceMode&&!expanded){
      layoutWidth=manualSize.logicalWidth;layoutHeight=manualSize.logicalHeight;
      scale=Math.min(manualSize.width/layoutWidth,widthLimit/layoutWidth,heightLimit/layoutHeight);
      displayWidth=layoutWidth*scale;displayHeight=layoutHeight*scale;
    }else if(viewportPage&&!graphic){
      layoutWidth=expanded?widthLimit:Math.min(current?.width||800,1600);
      layoutHeight=expanded?Math.max(heightLimit,stageMinHeight):Math.max(current?.height||600,stageMinHeight);
      scale=fitArea(layoutWidth,layoutHeight,htmlAreaBudget,1);
      displayWidth=layoutWidth*scale;displayHeight=layoutHeight*scale;
    }else if(graphic){
      layoutWidth=graphic.width;layoutHeight=graphic.height;
      // Pure vector SVGs target a balanced visual area inline (up to 6x for small icons)
      // and fill the viewport cleanly when expanded; embedded HTML SVGs stay <= 1x crisp.
      scale=!graphic.embedded
        ?(expanded?Math.min(widthLimit/layoutWidth,heightLimit/layoutHeight):fitArea(layoutWidth,layoutHeight,svgAreaBudget,6))
        :fitArea(layoutWidth,layoutHeight,htmlAreaBudget,1);
      displayWidth=layoutWidth*scale;displayHeight=layoutHeight*scale;
    }else if(compactPage){
      layoutWidth=contentWidth||layoutWidth;
      if(complete&&completeMeasured&&!expanded){
        if(lockedScale===null||Math.abs(widthLimit-lockedWidthLimit)>2){
          lockedScale=fitArea(layoutWidth,stableHeight,htmlAreaBudget,1);
          lockedWidthLimit=widthLimit;
        }
        layoutHeight=stableHeight;
        const maxInteractiveHeight=Math.max(heightLimit,920);
        scale=Math.min(lockedScale,widthLimit/layoutWidth,maxInteractiveHeight/layoutHeight);
        displayWidth=layoutWidth*scale;displayHeight=layoutHeight*scale;
      }else{
        layoutHeight=contentHeight;
        scale=fitArea(layoutWidth,layoutHeight,htmlAreaBudget,1);
        displayWidth=layoutWidth*scale;displayHeight=layoutHeight*scale;
      }
    }else{
      layoutWidth=Math.min(contentWidth||Math.min(current?.width||560,800),widthLimit/preferred);
      displayWidth=layoutWidth*scale;
      displayHeight=Math.min(heightLimit,Math.max(36,contentHeight*scale));
      layoutHeight=displayHeight/scale;
    }
    card.classList.toggle('visual-graphic',!!graphic);
    card.classList.toggle('visual-viewport-page',viewportPage);
    resetSize.hidden=!manualSize||expanded||sourceMode;resize.hidden=sourceMode||expanded;
    let effectiveCardWidth=availableWidth;
    if(!expanded){
      const toolbarMinimum=260+(manualSize?28:0)+(retry.hidden?0:75);
      const cardWidth=sourceMode?Math.min(availableWidth,680):Math.min(availableWidth-sideSpace,Math.max(toolbarMinimum,displayWidth));
      effectiveCardWidth=cardWidth;
      card.style.width=cardWidth+'px';
      viewport.style.width=(sourceMode?cardWidth:displayWidth)+'px';
      viewport.style.height=(sourceMode?Math.min(maxHeight,Math.max(240,displayHeight)):displayHeight)+'px';
      if(!sourceMode){resize.style.left=Math.round(displayWidth-5)+'px';resize.style.right='auto';}
      else{resize.style.left='';resize.style.right='';}
    }else{card.style.width='';viewport.style.width='100%';viewport.style.height='';resize.style.left='';resize.style.right='';effectiveCardWidth=card.clientWidth||innerWidth;}
    const compactThreshold=expanded?(isZoomableSvg()?580:460):0;
    card.classList.toggle('visual-page-compact-bar',expanded&&effectiveCardWidth<compactThreshold);
    const key=[layoutWidth,layoutHeight,scale,!!graphic,graphic?.embedded,compactPage].join(':');
    for(const child of viewport.querySelectorAll('iframe')){
      if(child.classList.contains('visual-page-previous'))continue;
      if(complete&&!completeMeasured&&!graphic&&!viewportPage&&!sourceMode){
        const probeW=Math.min(current?.width||800,1600),probeH=Math.max(contentHeight||0,current?.height||600);
        child.style.width=probeW+'px';child.style.height=probeH+'px';child.style.setProperty('--visual-scale',String(scale));
        continue;
      }
      child.style.width=layoutWidth+'px';child.style.height=layoutHeight+'px';child.style.setProperty('--visual-scale',String(scale));
    }
    applySvgZoom();
    if(key!==lastLayout||resetMeasure){lastLayout=key;frame.contentWindow?.postMessage({type:'xgent-visual-layout',token,graphic:!!graphic&&!graphic.embedded,embedded:!!graphic?.embedded,compact:compactPage,reset:resetMeasure},'*');resetMeasure=false;}
  }
  const layoutObserver=new ResizeObserver(scheduleLayout);layoutObserver.observe(host);if(area)layoutObserver.observe(area);
  window.addEventListener('resize',scheduleLayout);
  function finishResize(event){
    if(!drag||event.pointerId!==drag.id)return;drag=null;card.classList.remove('visual-page-resizing');saveSize();
    if(resize.hasPointerCapture(event.pointerId))resize.releasePointerCapture(event.pointerId);
  }
  resize.addEventListener('pointerdown',event=>{
    if(event.button!==0||expanded||sourceMode)return;
    event.preventDefault();event.stopPropagation();applyLayout();
    drag={id:event.pointerId,x:event.clientX,y:event.clientY,width:viewport.clientWidth,height:viewport.clientHeight,logicalWidth:layoutWidth,logicalHeight:layoutHeight};
    card.classList.add('visual-page-resizing');resize.setPointerCapture(event.pointerId);
  });
  resize.addEventListener('pointermove',event=>{
    if(!drag||event.pointerId!==drag.id)return;event.preventDefault();
    const delta=event.clientX-drag.x;
    manualSize={width:Math.max(82,drag.width+delta),logicalWidth:drag.logicalWidth,logicalHeight:drag.logicalHeight};scheduleLayout();
  });
  resize.addEventListener('pointerup',finishResize);resize.addEventListener('pointercancel',finishResize);resize.addEventListener('lostpointercapture',finishResize);
  resize.addEventListener('dblclick',resetSizing);resetSize.onclick=resetSizing;
  resize.addEventListener('keydown',event=>{
    if(['ArrowUp','ArrowDown','ArrowLeft','ArrowRight'].includes(event.key)){
      event.preventDefault();applyLayout();const bigger=['ArrowRight','ArrowDown'].includes(event.key);
      manualSize={width:Math.max(82,viewport.clientWidth*(bigger?1.1:1/1.1)),logicalWidth:layoutWidth,logicalHeight:layoutHeight};saveSize();scheduleLayout();
    }else if(event.key==='Home'){event.preventDefault();resetSizing();}
  });
  sourceView.addEventListener('scroll',()=>{
    if(sourceView.scrollTop===autoScrollTop){autoScrollTop=null;return;}
    sourceAtEnd=sourceView.scrollHeight-sourceView.scrollTop-sourceView.clientHeight<32;
  },{passive:true});
  function sourceSelected(){const selection=getSelection();return selection&&!selection.isCollapsed&&(sourceView.contains(selection.anchorNode)||sourceView.contains(selection.focusNode));}
  function paintSource(){
    sourcePaint=0;if(destroyed||!sourceMode||source===null)return;
    const selected=sourceSelected();
    if(complete){
      if(highlightedSource===source)return;
      if(selected)return;
      code.innerHTML=highlightMarkup(source);
      printedSource=source;highlightedSource=source;
      return;
    }
    if(printedSource===source&&highlightedSource===null)return;
    if(highlightedSource!==null){
      if(selected)return;
      highlightedSource=null;sourceText.data='';code.replaceChildren(sourceText);printedSource='';
    }
    const append=source.startsWith(printedSource);
    // Append to the same text node so a range in existing code stays selected.
    // A rare rewrite waits until the reader finishes selecting the old source.
    if(!append&&selected)return;
    const follow=!selected&&(printedSource?sourceAtEnd:!complete);
    if(append)sourceText.appendData(source.slice(printedSource.length));else sourceText.replaceData(0,sourceText.length,source);
    printedSource=source;
    if(follow&&!sourceScroll)sourceScroll=requestAnimationFrame(()=>{
      sourceScroll=0;if(sourceMode&&sourceAtEnd&&!sourceSelected()){sourceView.scrollTop=sourceView.scrollHeight;autoScrollTop=sourceView.scrollTop;}
    });
  }
  function scheduleSource(){if(sourceMode&&!sourcePaint)sourcePaint=requestAnimationFrame(paintSource);}
  function syncActionButtons(){
    wrapBtn.hidden=!sourceMode;
    download.hidden=!(current?.source_url||(complete&&source));
    sourceToggle.innerHTML=sourceMode?(previewIcon+'<span>预览</span>'):(codeIcon+'<span>源码</span>');
    sourceToggle.title=sourceMode?'返回预览':'查看源码';
    sourceToggle.setAttribute('aria-label',sourceMode?'预览':'源码');
    sourceToggle.setAttribute('aria-pressed',String(sourceMode));
    expand.innerHTML=expanded?(collapseIcon+'<span>关闭</span>'):(expandIcon+'<span>展开</span>');
    expand.title=expanded?'关闭页面':'展开页面';
    expand.setAttribute('aria-label',expanded?'关闭页面':'展开页面');
    expand.setAttribute('aria-expanded',String(expanded));
    applySvgZoom();
  }
  function setSourceMode(value){
    sourceMode=value;sourceView.hidden=!value;viewport.querySelectorAll('iframe').forEach(node=>node.hidden=value);card.classList.toggle('visual-source-mode',value);
    resize.hidden=value||expanded;
    syncActionButtons();
    scheduleLayout();
    if(value){clearTimeout(timer);timer=null;cancelAnimationFrame(sourcePaint);sourcePaint=0;paintSource();}
    else{cancelAnimationFrame(sourcePaint);cancelAnimationFrame(sourceScroll);sourcePaint=sourceScroll=0;if(complete)renderComplete();else renderDraft();}
  }
  function setExpanded(value,fromHistory=false){
    const next=!!value;
    if(expanded===next)return;
    expanded=next;card.classList.toggle('visual-page-expanded',next);card.setAttribute('role',next?'dialog':'region');
    resize.hidden=next||sourceMode;
    card.setAttribute('aria-modal',String(next));
    if(!next)resetSvgZoom();
    syncActionButtons();
    if(next){
      previousFocus=document.activeElement;expand.focus({preventScroll:true});
      if(fromHistory!==true&&!modalHistoryId){
        modalHistoryId=pushFullscreenModal(viaBack=>setExpanded(false,viaBack===true));
      }
    }else{
      const mid=modalHistoryId;modalHistoryId=null;
      const hadDeepLink=requested(owner,current?.index||0);
      if(mid)releaseFullscreenModal(mid,fromHistory!==true&&!hadDeepLink);
      previousFocus?.focus({preventScroll:true});
      if(hadDeepLink){const url=new URL(location.href),params=new URLSearchParams(url.hash.split('?')[1]||'');params.delete('visual_full');url.hash='/chat?'+params;history.replaceState(null,'',url);}
    }
    scheduleLayout();
  }
  function showPreview(){card.classList.remove('visual-page-loading','visual-page-error');card.classList.add('visual-page-ready');card.setAttribute('aria-busy',String(!complete));}
  function updateDownload(){
    const key=current.source_url||(complete?source:null);if(key===downloadKey)return;downloadKey=key;
    if(blobUrl){URL.revokeObjectURL(blobUrl);blobUrl=null;}
    if(current.source_url)download.href=current.source_url;
    else if(complete&&source){blobUrl=URL.createObjectURL(new Blob([source],{type:current.format==='svg'?'image/svg+xml':'text/html'}));download.href=blobUrl;}
    else download.removeAttribute('href');
    download.download='page.'+(current.format||'html');
    download.hidden=!(current.source_url||(complete&&source));
  }
  function flushDraft(){
    timer=null;if(destroyed||complete||sourceMode||!draftReady||draftInFlight||sentDraft===source)return;
    draftInFlight=true;sentDraft=source;
    frame.contentWindow.postMessage({type:'xgent-visual-draft',token,source:source||''},'*');
  }
  function renderDraft(){
    if(sourceMode||destroyed)return;
    if(!draftStarted){
      draftStarted=true;draftReady=false;draftInFlight=false;sentDraft=null;token=crypto.randomUUID();
      if(!graphic){frame.style.width=Math.min(current?.width||800,1600)+'px';frame.style.height=(current?.height||200)+'px';void frame.offsetWidth;}
      frame.srcdoc='<!doctype html><html'+(graphic&&!graphic.embedded?' data-xgent-graphic':'')+'><head>'+base+compactStyle+'</head><body><script>('+pageRuntime.toString()+')('+JSON.stringify(token)+',true);</script></body></html>';
    }
    if(!timer)timer=setTimeout(flushDraft,120);
  }
  function renderComplete(){
    if(sourceMode||destroyed)return;
    if(renderedSource===source)return;renderedSource=source;clearTimeout(timer);timer=null;draftReady=false;completeMeasured=false;lockedScale=null;lockedWidthLimit=0;lockedHeightFloor=0;
    token=crypto.randomUUID();const activeToken=token;
    const bridge='<script>('+pageRuntime.toString()+')('+JSON.stringify(token)+',false);</script>';
    // Keep the last draft visible until the complete page is ready.
    const next=document.createElement('iframe');next.className='visual-page-frame visual-page-staging';next.title=current.title||'渲染页面';next.setAttribute('sandbox','allow-scripts');next.referrerPolicy='no-referrer';next.hidden=sourceMode;
    if(!graphic){next.style.width=Math.min(current?.width||800,1600)+'px';next.style.height=Math.max(contentHeight||0,current?.height||600)+'px';}
    const old=frame;frame=next;viewport.insertBefore(next,old);old.className='visual-page-previous';
    if(!graphic)void next.offsetWidth;
    next.onload=()=>{if(destroyed||token!==activeToken)return;requestAnimationFrame(()=>{if(destroyed||token!==activeToken)return;next.classList.remove('visual-page-staging');old.remove();showPreview();status.hidden=true;applySvgZoom();if(!completeMeasured&&!sourceMode){resetMeasure=true;lastLayout='';scheduleLayout();}});};
    next.srcdoc='<!doctype html><html'+(graphic&&!graphic.embedded?' data-xgent-graphic':'')+'><head>'+base+compactStyle+bridge+'</head><body>'+source+'</body></html>';
    lastLayout='';scheduleLayout();
  }
  function accept(page){
    if(typeof page.source!=='string'||page.source.length>262144)throw new Error('页面内容无效');
    const isComplete=page.streaming!==true;
    if(complete&&!isComplete)return;
    const unchanged=source===page.source&&complete===isComplete;
    source=page.source;complete=isComplete;if(!unchanged)scheduleSource();
    if(!unchanged){declaredGraphic=drawingSize(source,current.format);if(declaredGraphic)graphic=declaredGraphic;}
    scheduleLayout();
    status.textContent=complete?'准备预览…':'生成中…';status.hidden=complete&&(sourceMode||renderedSource===source);
    if(!unchanged)card.setAttribute('aria-busy','true');frame.title=current.title||'渲染页面';updateDownload();
    if(!unchanged){if(sourceMode){card.setAttribute('aria-busy',String(!complete));}else if(complete)renderComplete();else renderDraft();}
  }
  async function load(){
    controller?.abort();controller=new AbortController();const activeRevision=++revision;retry.hidden=true;
    try{
      const response=await fetch(current.url,{credentials:'same-origin',signal:controller.signal});const page=await response.json();
      if(!response.ok)throw new Error(page.error||'页面读取失败');
      if(activeRevision!==revision||destroyed||!card.isConnected)return;
      if(page.version!==2)throw new Error('页面内容无效');accept({...page,streaming:false});
    }catch(error){if(error.name==='AbortError')return;status.hidden=false;status.textContent=error.message;retry.hidden=false;card.classList.add('visual-page-error');card.classList.remove('visual-page-loading');card.setAttribute('aria-busy','false');}
  }
  const instance={
    get frame(){return frame;},
    update(page,id){
      current=page;if(id!=null)owner=id;syncSizeKey();title.textContent=page.title||'渲染页面';card.setAttribute('aria-label',title.textContent);
      if(typeof page.source==='string'){controller?.abort();revision++;accept(page);}
      else if(source===null)load();else updateDownload();
      syncActionButtons();
      if(requested(owner,page.index||0))setExpanded(true,true);
    },
    expand:()=>setExpanded(true),
    destroy:()=>{destroyed=true;if(modalHistoryId){releaseFullscreenModal(modalHistoryId,false);modalHistoryId=null;}clearTimeout(timer);clearTimeout(copyTimer);cancelAnimationFrame(sourcePaint);cancelAnimationFrame(sourceScroll);layoutObserver.disconnect();window.removeEventListener('resize',scheduleLayout);document.removeEventListener('selectionchange',scheduleSource);controller?.abort();if(blobUrl)URL.revokeObjectURL(blobUrl);instances.delete(instance);card.remove();},
    receive(data){
      if(data.token!==token)return;
      if(data.type==='xgent-visual-draft-ready'){draftReady=true;lastLayout='';scheduleLayout();flushDraft();}
      else if(data.type==='xgent-visual-ready'){lastLayout='';scheduleLayout();}
      else if(data.type==='xgent-visual-painted'){draftInFlight=false;if(data.visible)showPreview();if(sentDraft!==source&&!sourceMode)renderDraft();}
      else if(data.type==='xgent-visual-size'&&Number.isFinite(data.height)&&data.height>0&&!declaredGraphic){
        if(sourceMode)return;
        const probeFloor=Math.min(current?.width||800,1600,240);
        if(complete&&!completeMeasured&&!graphic&&!viewportPage&&Number.isFinite(data.viewportWidth)&&data.viewportWidth<probeFloor){
          resetMeasure=true;lastLayout='';scheduleLayout();return;
        }
        measured=true;if(complete)completeMeasured=true;
        const size=data.drawing;
        graphic=size&&Number.isFinite(size.width+size.height)&&size.width>0&&size.height>0?
          {width:Math.min(100000,size.width),height:Math.min(100000,size.height),embedded:size.embedded===true}:null;
        contentHeight=Math.min(100000,data.height);
        compactPage=data.compact===true;
        viewportPage=data.viewportPage===true;
        stageMinHeight=viewportPage&&Number.isFinite(data.minHeight)?Math.max(0,Math.min(100000,data.minHeight)):0;
        if(viewportPage&&manualSize&&manualSize.logicalHeight<Math.max(stageMinHeight,current?.height||600)){
          manualSize={...manualSize,logicalHeight:Math.max(stageMinHeight,current?.height||600)};saveSize();
        }
        if(data.compact&&Number.isFinite(data.width)&&data.width>0)contentWidth=Math.min(100000,data.width);
        scheduleLayout();
      }
    },
    close:()=>{if(expanded)setExpanded(false);}
  };
  entry.visualPage=instance;instances.add(instance);
  expand.onclick=()=>setExpanded(!expanded);retry.onclick=()=>{renderedSource=null;if(current.url)load();else if(complete)renderComplete();else{draftStarted=false;renderDraft();}};
  sourceToggle.onclick=()=>setSourceMode(!sourceMode);
  wrapBtn.onclick=()=>{const wrapped=sourceView.classList.toggle('wrapped');wrapBtn.classList.toggle('done',wrapped);wrapBtn.setAttribute('aria-pressed',String(wrapped));};
  copy.onclick=async()=>{
    try{
      await navigator.clipboard.writeText(source||'');
      copy.innerHTML=checkIcon+'<span>已复制</span>';copy.classList.add('done');
      clearTimeout(copyTimer);copyTimer=setTimeout(()=>{copy.innerHTML=copyIcon+'<span>复制</span>';copy.classList.remove('done');},1400);
    }catch{
      copy.innerHTML=copyIcon+'<span>失败</span>';
      clearTimeout(copyTimer);copyTimer=setTimeout(()=>{copy.innerHTML=copyIcon+'<span>复制</span>';},1400);
    }
  };
  document.addEventListener('selectionchange',scheduleSource);
  instance.update(descriptor,recordId);
}

export function syncReplyPages(entry,pages,recordId,display=entry.webDisplay){
  const descriptors=new Map((Array.isArray(pages)?pages:[]).map(page=>[page.index,page]));
  for(const segment of display?.segments||[]){
    if(!Number.isSafeInteger(segment.visual_index)||typeof segment.visual_source!=='string')continue;
    const index=segment.visual_index;
    descriptors.set(index,{...descriptors.get(index),version:2,index,title:segment.visual_title,format:segment.visual_format,source:segment.visual_source,streaming:segment.visual_pending===true});
  }
  const mounted=entry.visualPages||=new Map(),keep=new Set();
  for(const [index,descriptor] of descriptors){
    if(!Number.isSafeInteger(index)||index<0||index>=4)continue;
    const slot=entry.body.querySelector('[data-visual-index="'+index+'"]');if(!slot)continue;
    keep.add(index);let child=mounted.get(index);
    if(child?.body!==slot){child?.visualPage?.destroy();child={body:slot};mounted.set(index,child);}
    syncVisualPage(child,descriptor,recordId,slot);
  }
  for(const [index,child] of mounted)if(!keep.has(index)){child.visualPage?.destroy();mounted.delete(index);}
}
window.addEventListener('message',event=>{if(!event.data?.type?.startsWith('xgent-visual-'))return;for(const instance of instances)if(event.source===instance.frame.contentWindow)instance.receive(event.data);});
document.addEventListener('keydown',event=>{if(event.key==='Escape')for(const instance of instances)instance.close();});
window.addEventListener('xgent-auth-expired',()=>{for(const instance of instances)instance.destroy();});

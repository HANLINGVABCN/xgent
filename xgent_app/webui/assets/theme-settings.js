import {el,icon,readPreference} from './ui.js';
import {themePresets} from './theme-presets.js';
import {getThemePalette,setThemePalette} from './theme.js';

function syncPaletteChoices(list=document){
  const selected=getThemePalette();
  for(const item of list.querySelectorAll('[data-palette-choice]')){
    const active=item.dataset.paletteChoice===selected;
    item.setAttribute('aria-checked',String(active));
    item.tabIndex=active?0:-1;
  }
  const mode=readPreference('xgent-theme','system');
  for(const select of list.querySelectorAll('.theme-settings-card [name=theme]'))select.value=mode;
  for(const btn of list.querySelectorAll('.theme-mode-seg [data-theme-mode]')){
    const active=btn.dataset.themeMode===mode;
    btn.classList.toggle('active',active);
    btn.setAttribute('aria-pressed',String(active));
  }
}
window.addEventListener('xgent-theme-applied',()=>syncPaletteChoices());
const content=document.getElementById('settings-content');
if(content)new MutationObserver(()=>syncPaletteChoices()).observe(content,{childList:true});

export function themePicker(){
  const list=el('div',{class:'theme-grid',role:'radiogroup','aria-label':'界面主题'});
  for(const preset of themePresets){
    const swatch=el('span',{class:'theme-swatch','aria-hidden':'true'},
      el('i',{class:'theme-mini-sidebar'}),
      el('span',{class:'theme-mini-dots'},
        el('i',{class:'theme-dot-ink'}),
        el('i',{class:'theme-dot-accent'}),
        el('i',{class:'theme-dot-soft'})
      )
    );
    const option=el('button',{type:'button',class:'theme-option',role:'radio','data-palette-choice':preset.id,'aria-label':preset.name,
      title:preset.description,onclick:()=>setThemePalette(preset.id)},swatch,
      el('span',{class:'theme-option-body'},
        el('span',{class:'theme-option-label'},
          el('span',{class:'theme-letter'},preset.label),
          el('strong',{},preset.name),
          preset.id==='neon'?el('small',{class:'theme-default'},'默认'):null,
          icon('check','theme-selected')),
        el('span',{class:'theme-description'},preset.description)));
    for(const [name,value] of Object.entries({
      '--preview-bg':preset.background,
      '--preview-sidebar':preset.sidebar,
      '--preview-accent':preset.accent,
      '--preview-ink':preset.colors[0],
      '--preview-dark-bg':preset.darkBackground,
      '--preview-dark-sidebar':preset.darkSidebar,
      '--preview-dark-accent':preset.darkAccent,
      '--preview-dark-input':preset.darkInput,
      '--preview-gradient':'linear-gradient(135deg,'+preset.colors.join(',')+')'
    }))option.style.setProperty(name,value);
    list.append(option);
  }
  list.addEventListener('keydown',event=>{
    if(!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End'].includes(event.key))return;
    const choices=[...list.children],current=choices.indexOf(document.activeElement);if(current<0)return;
    event.preventDefault();const columns=getComputedStyle(list).gridTemplateColumns.split(' ').length;
    const delta=event.key==='ArrowUp'?-columns:event.key==='ArrowDown'?columns:event.key==='ArrowLeft'?-1:1;
    const index=event.key==='Home'?0:event.key==='End'?choices.length-1:(current+delta+choices.length)%choices.length;
    choices[index].focus();setThemePalette(choices[index].dataset.paletteChoice);
  });
  syncPaletteChoices(list);
  return list;
}

/* Theme identifiers are stable; palettes use refined luminous surfaces & clear accent highlights. */
export const DEFAULT_PALETTE='neon';
export const themePresets=Object.freeze([
  {id:'neon',label:'a',name:'晨雾靛蓝',description:'纯净纸白 · 靛蓝高亮',colors:['#4f46e5','#6366f1','#a5b4fc'],background:'#fbfbfd',sidebar:'#f4f5f8',accent:'#4f46e5',darkBackground:'#0c0d12',darkSidebar:'#101118',darkAccent:'#818cf8',darkInput:'#1b1e28'},
  {id:'slate',label:'b',name:'青石冷雾',description:'北欧冷灰 · 晴海冰青',colors:['#0284c7','#0ea5e9','#7dd3fc'],background:'#f8fafc',sidebar:'#f0f4f8',accent:'#0284c7',darkBackground:'#0a0f16',darkSidebar:'#0d131c',darkAccent:'#38bdf8',darkInput:'#17202d'},
  {id:'gold',label:'c',name:'暖砂陶白',description:'温润宣纸 · 陶土琥珀',colors:['#b45309','#d97706','#f2cf8d'],background:'#faf8f4',sidebar:'#f3efe7',accent:'#b45309',darkBackground:'#11100e',darkSidebar:'#141210',darkAccent:'#e5b869',darkInput:'#211e1a'},
  {id:'mono',label:'d',name:'纯粹画廊',description:'克制素灰 · 零色相干扰',colors:['#3f3f46','#71717a','#d4d4d8'],background:'#ffffff',sidebar:'#f6f6f8',accent:'#3f3f46',darkBackground:'#0b0b0d',darkSidebar:'#0f0f12',darkAccent:'#d4d4d8',darkInput:'#1b1b20'},
  {id:'duo',label:'e',name:'钴蓝赤铜',description:'清透钴蓝 · 赤铜暖意',colors:['#2563eb','#0ea5e9','#ea580c'],background:'#f6f8fb',sidebar:'#eef3f9',accent:'#2563eb',darkBackground:'#080d16',darkSidebar:'#0b111d',darkAccent:'#60a5fa',darkInput:'#162033'},
  {id:'forest',label:'f',name:'松烟墨绿',description:'松石微青 · 翡翠常青',colors:['#0f7655','#10b981','#6ee7b7'],background:'#f6f8f6',sidebar:'#eef3ef',accent:'#0f7655',darkBackground:'#09100c',darkSidebar:'#0c1510',darkAccent:'#34d399',darkInput:'#17241d'},
]);
export function normalizePalette(value){return themePresets.some(preset=>preset.id===value)?value:DEFAULT_PALETTE;}

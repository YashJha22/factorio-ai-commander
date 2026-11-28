-- 插件效果探针：probe_lua.py 会把换行换成空格，所以这个文件里不能有行内 -- 注释（这一行在上传前删掉）
local s=game.surfaces[1] local f=game.forces.player local out={}
local function p(x) out[#out+1]=tostring(x) end
local function ser(t,d) d=d or 0 if type(t)~='table' then return tostring(t) end if d>4 then return '{..}' end local r={} for k,v in pairs(t) do r[#r+1]=tostring(k)..'='..ser(v,d+1) end return '{'..table.concat(r,',')..'}' end
for _,e in pairs(s.find_entities_filtered{area={{3990,3990},{4080,4080}}}) do if e.type~='character' then e.destroy() end end
for name,it in pairs(prototypes.item) do if it.type=='module' then p('MOD '..name..' cat='..it.category..' tier='..it.tier..' eff='..ser(it.module_effects)) end end
for _,n in pairs({'assembling-machine-2','assembling-machine-3','chemical-plant','oil-refinery','electric-mining-drill','pumpjack','lab','electric-furnace','steel-furnace','beacon'}) do local pr=prototypes.entity[n]
  if pr then p('ENT '..n..' slots='..tostring(pr.module_inventory_size)..' allowed='..ser(pr.allowed_effects)..' cats='..ser(pr.allowed_module_categories)..' recv='..ser(pr.effect_receiver)) end end
for _,n in pairs({'iron-gear-wheel','plastic-bar','automation-science-pack','chemical-science-pack','productivity-module','basic-oil-processing','advanced-circuit','electronic-circuit','engine-unit','sulfur','rail'}) do local r=prototypes.recipe[n]
  if r then p('REC '..n..' allowed='..ser(r.allowed_effects)..' maxprod='..tostring(r.maximum_productivity)..' cats='..ser(r.allowed_module_categories)) end end
local inv={} for k,v in pairs(defines.inventory) do if k:find('module') then inv[#inv+1]=k..'='..v end end p('INV '..table.concat(inv,' '))
s.create_entity{name='electric-energy-interface',position={4000,4000},force=f}
for x=4002,4040,6 do s.create_entity{name='medium-electric-pole',position={x+0.5,4004.5},force=f} end
for x=4030,4040 do for y=4010,4020 do s.set_tiles({{name='grass-1',position={x,y}}}) end end
for x=4030,4033 do for y=4010,4013 do s.create_entity{name='iron-ore',position={x+0.5,y+0.5},amount=10000} end end
s.create_entity{name='crude-oil',position={4038.5,4011.5},amount=300000}
local ents={}
local function mk(n,x,y,extra) local a={name=n,position={x,y},force=f} for k,v in pairs(extra or {}) do a[k]=v end local e=s.create_entity(a) ents[#ents+1]=e return e end
local am=mk('assembling-machine-3',4004.5,4008.5,{recipe='iron-gear-wheel'})
local ch=mk('chemical-plant',4010.5,4008.5,{recipe='plastic-bar'})
local rf=mk('oil-refinery',4017.5,4009.5,{recipe='basic-oil-processing'})
local dr=mk('electric-mining-drill',4032,4012)
local pj=mk('pumpjack',4038.5,4011.5)
local lb=mk('lab',4024.5,4008.5)
local function show(tag) for _,e in pairs(ents) do if e and e.valid then
  local ok1,cs=pcall(function() return e.crafting_speed end) local ok2,mu=pcall(function() return e.prototype.get_max_energy_usage(e.quality) end)
  p(tag..' '..e.name..' cs='..tostring(ok1 and cs)..' speed_b='..string.format('%.3f',e.speed_bonus)..' prod_b='..string.format('%.3f',e.productivity_bonus)..' cons_b='..string.format('%.3f',e.consumption_bonus)..' maxuse='..tostring(ok2 and mu)) end end end
show('BASE')
local function put(e,mods) local mi=e.get_module_inventory() for _,m in pairs(mods) do mi.insert{name=m,count=1} end end
put(am,{'productivity-module-3','productivity-module-3','productivity-module-3','productivity-module-3'})
put(ch,{'speed-module-3','speed-module-3','speed-module-3'})
put(rf,{'efficiency-module-3','efficiency-module-3','efficiency-module-3'})
put(dr,{'productivity-module','speed-module','efficiency-module'})
put(pj,{'speed-module-2','speed-module-2'})
put(lb,{'productivity-module-2','speed-module'})
show('MOD')
local am2=mk('assembling-machine-3',4004.5,4016.5,{recipe='iron-gear-wheel'}) put(am2,{'efficiency-module-3','efficiency-module-3','efficiency-module-3','efficiency-module-3'})
local am3=mk('assembling-machine-3',4010.5,4016.5,{recipe='automation-science-pack'}) put(am3,{'productivity-module-3','productivity-module-3','productivity-module-3','productivity-module-3'})
show('CLAMP')
local a2=s.create_entity{name='assembling-machine-2',position={4004.5,4024.5},force=f,recipe='iron-gear-wheel'} put(a2,{'speed-module','speed-module'})
local a3=s.create_entity{name='assembling-machine-3',position={4004.5,4024.5},force=f,fast_replace=true,spill=false}
p('FR valid_old='..tostring(a2.valid)..' new_mods='..ser(a3 and a3.get_module_inventory().get_contents()))
local ok,err=pcall(function()
  local g=s.create_entity{name='entity-ghost',inner_name='assembling-machine-3',position={4010.5,4024.5},force=f,recipe='iron-gear-wheel'}
  g.insert_plan={{id={name='speed-module'},items={in_inventory={{inventory=defines.inventory.crafter_modules,stack=0,count=1},{inventory=defines.inventory.crafter_modules,stack=1,count=1}}}}}
  p('GHOST plan='..ser(g.insert_plan)..' req='..ser(g.item_requests))
end) if not ok then p('GHOST ERR '..tostring(err)) end
ok,err=pcall(function()
  local b=s.create_entity{name='assembling-machine-3',position={4016.5,4024.5},force=f,recipe='iron-gear-wheel'}
  local px=s.create_entity{name='item-request-proxy',target=b,position=b.position,force=f,modules={{id={name='productivity-module'},items={in_inventory={{inventory=defines.inventory.crafter_modules,stack=0,count=1},{inventory=defines.inventory.crafter_modules,stack=1,count=1}}}}}}
  p('PROXY ok='..tostring(px and px.valid)..' req='..ser(px and px.item_requests)..' target_proxy='..tostring(b.item_request_proxy~=nil))
end) if not ok then p('PROXY ERR '..tostring(err)) end
rcon.print(table.concat(out,'\n'))

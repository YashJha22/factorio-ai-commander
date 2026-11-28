local s=game.surfaces[1] local f=game.forces.player local out={}
local function p(x) out[#out+1]=tostring(x) end
for _,e in pairs(s.find_entities_filtered{area={{3990,3990},{4040,4045}}}) do if e.type~='character' then e.destroy() end end
local function mk(n,x,y,d,extra) local a={name=n,position={x,y},direction=d or defines.direction.north,force=f} if extra then for k,v in pairs(extra) do a[k]=v end end return s.create_entity(a) end
for _,n in pairs({'assembling-machine-1','assembling-machine-2','assembling-machine-3','stone-furnace','steel-furnace','electric-furnace','inserter','fast-inserter','bulk-inserter','long-handed-inserter','burner-inserter','transport-belt','fast-transport-belt','express-transport-belt','underground-belt','splitter','electric-mining-drill','small-electric-pole','medium-electric-pole'}) do
  local pr=prototypes.entity[n] if pr then p(n..' frg='..tostring(pr.fast_replaceable_group)..' next='..tostring(pr.next_upgrade and pr.next_upgrade.name)..' slots='..tostring(pr.module_inventory_size)) end
end
local ok,err=pcall(function()
  local belts={}
  for x=4000,4010 do belts[x]=mk('transport-belt',x+0.5,4010.5,defines.direction.east) end
  local tl=belts[4003].get_transport_line(1) local n=0
  for _,pos in pairs({0,0.25,0.5,0.75}) do if tl.insert_at(pos,{name='coal',count=1}) then n=n+1 end end
  p('belt inserted='..n..' before='..belts[4003].get_item_count('coal'))
  local nb=s.create_entity{name='fast-transport-belt',position={4003.5,4010.5},direction=defines.direction.east,force=f,fast_replace=true,spill=false}
  p('belt after='..nb.get_item_count('coal'))
end) if not ok then p('belt ERR '..tostring(err)) end
ok,err=pcall(function()
  local ch=s.create_entity{name='character',position={4015,4020},force=f}
  ch.insert{name='assembling-machine-2',count=2}
  local a=mk('assembling-machine-1',4015.5,4015.5) a.set_recipe('iron-gear-wheel')
  a.get_inventory(defines.inventory.crafter_input).insert{name='iron-plate',count=10}
  local b=s.create_entity{name='assembling-machine-2',position={4015.5,4015.5},force=f,fast_replace=true,character=ch,spill=false}
  p('char replace new='..tostring(b and b.name)..' am2_left='..ch.get_item_count('assembling-machine-2')..' am1_got='..ch.get_item_count('assembling-machine-1')..' plates='..ch.get_item_count('iron-plate'))
  ch.destroy()
end) if not ok then p('char ERR '..tostring(err)) end
rcon.print(table.concat(out,'\n'))

local s=game.surfaces[1] local f=game.forces.player local out={}
local function p(x) out[#out+1]=tostring(x) end
s.request_to_generate_chunks({4010,4010},2) s.force_generate_chunk_requests()
for _,e in pairs(s.find_entities_filtered{area={{3990,3990},{4040,4045}}}) do if e.type~='character' then e.destroy() end end
s.set_tiles((function() local t={} for x=3990,4040 do for y=3990,4045 do t[#t+1]={name='grass-1',position={x,y}} end end return t end)())
local red=defines.wire_connector_id.circuit_red
local function mk(n,x,y,d,extra) local a={name=n,position={x,y},direction=d or defines.direction.north,force=f} if extra then for k,v in pairs(extra) do a[k]=v end end return s.create_entity(a) end
local function up(n,x,y,d,extra) local a={name=n,position={x,y},direction=d or defines.direction.north,force=f,fast_replace=true,spill=false,raise_built=true} if extra then for k,v in pairs(extra) do a[k]=v end end return s.create_entity(a) end
local ok,err=pcall(function()
  local a=mk('assembling-machine-1',4000.5,4000.5) a.set_recipe('iron-gear-wheel')
  a.get_inventory(defines.inventory.crafter_input).insert{name='iron-plate',count=40}
  a.get_inventory(defines.inventory.crafter_output).insert{name='iron-gear-wheel',count=7}
  local un=a.unit_number
  local b=up('assembling-machine-2',4000.5,4000.5)
  p('am: new='..tostring(b and b.name)..' un '..un..'->'..tostring(b and b.unit_number)..' old_valid='..tostring(a.valid))
  if b then p('am recipe='..tostring(b.get_recipe() and b.get_recipe().name)..' in='..b.get_inventory(defines.inventory.crafter_input).get_item_count('iron-plate')..' out='..b.get_inventory(defines.inventory.crafter_output).get_item_count('iron-gear-wheel')) end
end) if not ok then p('am ERR '..tostring(err)) end
ok,err=pcall(function()
  local a=mk('stone-furnace',4005,4000)
  a.get_inventory(defines.inventory.fuel).insert{name='coal',count=10}
  a.get_inventory(defines.inventory.crafter_input).insert{name='iron-ore',count=20}
  local b=up('steel-furnace',4005,4000)
  p('furn: new='..tostring(b and b.name))
  if b then p('furn coal='..b.get_inventory(defines.inventory.fuel).get_item_count('coal')..' ore='..b.get_inventory(defines.inventory.crafter_input).get_item_count('iron-ore')) end
end) if not ok then p('furn ERR '..tostring(err)) end
ok,err=pcall(function()
  local belts={}
  for x=4000,4010 do belts[x]=mk('transport-belt',x+0.5,4010.5,defines.direction.east) end
  for i=1,6 do belts[4003].get_transport_line(1).insert_at_back({name='coal',count=1}) end
  local ins=mk('inserter',4005.5,4011.5,defines.direction.north)
  local bcb=belts[4003].get_or_create_control_behavior() bcb.read_contents=true bcb.read_contents_mode=defines.control_behavior.transport_belt.content_read_mode.hold
  ins.get_wire_connector(red,true).connect_to(belts[4003].get_wire_connector(red,true),false)
  local icb=ins.get_or_create_control_behavior() icb.circuit_enable_disable=true icb.circuit_condition={first_signal={type='item',name='coal'},comparator='≥',constant=3}
  local ni=up('fast-inserter',4005.5,4011.5,defines.direction.north)
  p('ins: new='..tostring(ni and ni.name))
  if ni then local cb=ni.get_control_behavior() local w=ni.get_wire_connector(red,false) local nc=0 if w then nc=w.connection_count end
    p('ins cb='..tostring(cb and cb.circuit_enable_disable)..' cond='..tostring(cb and cb.circuit_condition and cb.circuit_condition.constant)..' wires='..nc) end
  local nb=up('fast-transport-belt',4003.5,4010.5,defines.direction.east)
  p('belt: new='..tostring(nb and nb.name))
  if nb then local cb=nb.get_control_behavior() local w=nb.get_wire_connector(red,false)
    p('belt read='..tostring(cb and cb.read_contents)..' mode='..tostring(cb and cb.read_contents_mode)..' wires='..tostring(w and w.connection_count)..' coal='..nb.get_item_count('coal')) end
end) if not ok then p('belt ERR '..tostring(err)) end
ok,err=pcall(function()
  local i1=mk('underground-belt',4000.5,4020.5,defines.direction.east,{type='input'})
  local o1=mk('underground-belt',4004.5,4020.5,defines.direction.east,{type='output'})
  p('ug pair before='..tostring(i1.underground_belt_neighbour and i1.underground_belt_neighbour.name))
  local ni=up('fast-underground-belt',4000.5,4020.5,defines.direction.east,{type='input'})
  p('ug new='..tostring(ni and ni.name)..' type='..tostring(ni and ni.belt_to_ground_type))
  local o=s.find_entities_filtered{position={4004.5,4020.5},type='underground-belt'}[1]
  p('ug out now='..tostring(o and o.name)..' nb='..tostring(ni and ni.underground_belt_neighbour and ni.underground_belt_neighbour.name))
  if o and o.name=='underground-belt' then local no=up('fast-underground-belt',4004.5,4020.5,defines.direction.east,{type='output'})
    p('ug out2='..tostring(no and no.name)..' nb='..tostring(no and no.underground_belt_neighbour and no.underground_belt_neighbour.position.x)) end
end) if not ok then p('ug ERR '..tostring(err)) end
ok,err=pcall(function()
  local sp=mk('splitter',4001,4030.5,defines.direction.east) sp.splitter_input_priority='left' sp.splitter_output_priority='right'
  local ns=up('fast-splitter',4001,4030.5,defines.direction.east)
  p('split new='..tostring(ns and ns.name)..' in='..tostring(ns and ns.splitter_input_priority)..' out='..tostring(ns and ns.splitter_output_priority))
end) if not ok then p('split ERR '..tostring(err)) end
ok,err=pcall(function()
  local a=mk('assembling-machine-1',4010.5,4000.5) a.set_recipe('iron-gear-wheel')
  local r=a.order_upgrade{target='assembling-machine-2',force=f}
  p('order_upgrade ret='..tostring(r)..' marked='..tostring(a.to_be_upgraded())..' tgt='..tostring(a.get_upgrade_target() and a.get_upgrade_target().name))
  local b=up('assembling-machine-3',4010.5,4000.5)
  p('after replace marked entity new='..tostring(b and b.name)..' recipe='..tostring(b and b.get_recipe() and b.get_recipe().name))
end) if not ok then p('order ERR '..tostring(err)) end
ok,err=pcall(function()
  local a=mk('inserter',4020.5,4000.5)
  local b=up('long-handed-inserter',4020.5,4000.5)
  p('ins->long new='..tostring(b and b.name))
  local c=mk('electric-mining-drill',4025.5,4000.5)
  local d=up('assembling-machine-2',4025.5,4000.5)
  p('drill->am2 new='..tostring(d and d.name)..' drill_valid='..tostring(c.valid))
end) if not ok then p('misc ERR '..tostring(err)) end
rcon.print(table.concat(out,'\n'))

-- 火车控制与状态查询（Factorio 2.1 LuaSchedule / LuaTrain API）。
-- 本模块不保存跨 tick 的可变状态（联机安全）。

local util = require("modules.util")

local T = {}

local TRAIN_STATE_NAME = {}
for k, v in pairs(defines.train_state) do TRAIN_STATE_NAME[v] = k end

local UNLIMITED_TRAINS_LIMIT = 4294967295

local function make_signal(s)
  if type(s) == "table" and type(s.name) == "string" and s.name ~= "" then
    return { type = s.type or "virtual", name = s.name }
  end
  if type(s) ~= "string" or s == "" then return nil end
  if prototypes.virtual_signal[s] then return { type = "virtual", name = s } end
  if prototypes.item[s] then return { type = "item", name = s } end
  if prototypes.fluid[s] then return { type = "fluid", name = s } end
  if string.sub(s, 1, 7) == "signal-" then return { type = "virtual", name = s } end
  return { type = "item", name = s }
end

local function train_locomotives(tr)
  local out = {}
  for _, group in pairs(tr.locomotives or {}) do
    for _, l in pairs(group) do
      if l and l.valid then out[#out + 1] = l end
    end
  end
  return out
end

local function station_kind(name)
  if type(name) ~= "string" then return "other" end
  if string.sub(name, 1, 4) == "[L] " then return "load" end
  if string.sub(name, 1, 4) == "[U] " then return "unload" end
  if name == "[Refuel]" or string.sub(name, 1, 8) == "[Refuel]" then return "refuel" end
  return "other"
end

local function clean_trains_limit(lim)
  if type(lim) ~= "number" or lim >= UNLIMITED_TRAINS_LIMIT then return nil end
  return lim
end

local function apply_station_limit(surf, force, t)
  if type(t) ~= "table" or t.pos == nil then return false end
  local ok_p, pos = pcall(util.pos, t.pos)
  if not ok_p then return false end
  local stops = surf.find_entities_filtered {
    type = "train-stop", position = pos, radius = 2, force = force, limit = 1,
  }
  local st = stops[1]
  if not (st and st.valid) then return false end
  if t.clear_limit then
    pcall(function() st.trains_limit = nil end)
  elseif type(t.limit) == "number" then
    pcall(function() st.trains_limit = math.max(0, math.floor(t.limit)) end)
  end
  local sig = make_signal(t.signal)
  if t.set_trains_limit ~= nil or sig ~= nil then
    pcall(function()
      local cb = st.get_or_create_control_behavior()
      if cb then
        if t.set_trains_limit ~= nil then
          cb.set_trains_limit = t.set_trains_limit and true or false
        end
        if sig ~= nil then
          cb.trains_limit_signal = sig
        end
      end
    end)
  end
  return true
end

local function train_fuel_min(tr)
  local fuel_min = nil
  for _, l in ipairs(train_locomotives(tr)) do
    local inv = l.get_inventory(defines.inventory.fuel)
    local c = inv and inv.get_item_count() or 0
    if fuel_min == nil or c < fuel_min then fuel_min = c end
  end
  return fuel_min or 0
end

local function train_group_of(tr)
  local ok_g, grp = pcall(function() return tr.group end)
  if ok_g and type(grp) == "string" and grp ~= "" then return grp end
  local ok_s, sch = pcall(function() return tr.get_schedule() end)
  if ok_s and sch and sch.valid then
    local ok_sg, sgrp = pcall(function() return sch.group end)
    if ok_sg and type(sgrp) == "string" and sgrp ~= "" then return sgrp end
  end
  return nil
end

local function train_interrupts_count(tr)
  local ok_s, sch = pcall(function() return tr.get_schedule() end)
  if not (ok_s and sch and sch.valid) then return 0 end
  local ok_i, ints = pcall(function() return sch.get_interrupts() end)
  if ok_i and type(ints) == "table" then return #ints end
  return 0
end

--- 配置已建成列车的时刻表、2.1 中断规则、分组、起始燃料与自动模式。
--- args: { pos={x,y}, records={ {station=..., wait_conditions=...}, ... },
---         interrupts={ {name=..., conditions={...}, targets={...}}, ... },
---         clear_interrupts=false, group=...,
---         station_limits={ {pos={x,y}, limit=..., set_trains_limit=..., signal="signal-L"}, ... },
---         fuel_item="coal", fuel_count=100, insert_fuel=false, request_fuel=false, auto=true, surface=... }
function T.setup_train(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force(args.force)
  local pos = util.pos(args.pos)
  local locos = surf.find_entities_filtered {
    type = "locomotive", position = pos, radius = 3, force = force, limit = 1,
  }
  local loco = locos[1]
  if not loco or not loco.valid then
    return { ok = false, reason = "未找到机车 @" .. pos.x .. "," .. pos.y }
  end
  local tr = loco.train
  if not tr or not tr.valid then
    return { ok = false, reason = "机车未编组为列车" }
  end
  local fueled = 0
  local fuel_requested = 0
  if args.insert_fuel and type(args.fuel_item) == "string" and (args.fuel_count or 0) > 0 then
    local n = math.floor(args.fuel_count)
    for _, l in ipairs(train_locomotives(tr)) do
      local inv = l.get_inventory(defines.inventory.fuel)
      if inv then
        fueled = fueled + inv.insert { name = args.fuel_item, count = n }
      end
    end
  elseif args.request_fuel and type(args.fuel_item) == "string" and (args.fuel_count or 0) > 0 then
    local proto_item = prototypes.item[args.fuel_item]
    if proto_item then
      local stack_sz = proto_item.stack_size or 50
      local want = math.floor(args.fuel_count)
      for _, l in ipairs(train_locomotives(tr)) do
        local inv = l.get_inventory(defines.inventory.fuel)
        local max_slots = (inv and #inv) or 3
        local slots = {}
        local rem = want
        local s_idx = 0
        while rem > 0 and s_idx < max_slots do
          local take = math.min(rem, stack_sz)
          slots[#slots + 1] = { inventory = defines.inventory.fuel, stack = s_idx, count = take }
          rem = rem - take
          s_idx = s_idx + 1
        end
        if #slots > 0 then
          local ok_req, proxy = pcall(function()
            return surf.create_entity {
              name = "item-request-proxy",
              position = l.position,
              force = force,
              target = l,
              modules = { { id = { name = args.fuel_item }, items = { in_inventory = slots } } },
            }
          end)
          if ok_req and proxy then
            fuel_requested = fuel_requested + (want - rem)
          end
        end
      end
    end
  end
  local train_group = nil
  if type(args.group) == "string" and args.group ~= "" then
    local ok_grp = pcall(function() tr.group = args.group end)
    if not ok_grp then
      local ok_s, sch_g = pcall(function() return tr.get_schedule() end)
      if ok_s and sch_g and sch_g.valid then
        ok_grp = pcall(function() sch_g.group = args.group end)
      end
    end
    if ok_grp then train_group = args.group end
  end
  if type(args.records) == "table" and #args.records > 0 then
    local ok_s, sch = pcall(function() return tr.get_schedule() end)
    if ok_s and sch and sch.valid then
      local ok_set = pcall(function() sch.set_records(args.records) end)
      if not ok_set then
        pcall(function() sch.clear_records() end)
        for _, rec in ipairs(args.records) do
          pcall(function() sch.add_record(rec) end)
        end
      end
    end
  end
  local interrupts_set = 0
  local interrupts_ok = nil
  local interrupts_error = nil
  if args.clear_interrupts then
    local ok_s, sch = pcall(function() return tr.get_schedule() end)
    if ok_s and sch and sch.valid then
      local ok_clr, err_clr = pcall(function() sch.clear_interrupts() end)
      interrupts_ok = ok_clr
      if not ok_clr then interrupts_error = tostring(err_clr) end
    else
      interrupts_ok = false
      interrupts_error = "无法获取列车时刻表"
    end
  end
  if type(args.interrupts) == "table" and #args.interrupts > 0 then
    interrupts_ok = false
    interrupts_error = nil
    local ok_s, sch = pcall(function() return tr.get_schedule() end)
    if ok_s and sch and sch.valid then
      local ok_set, err_set = pcall(function() sch.set_interrupts(args.interrupts) end)
      if ok_set then
        interrupts_set = #args.interrupts
        interrupts_ok = true
      else
        interrupts_error = tostring(err_set)
        pcall(function() sch.clear_interrupts() end)
        for _, intr in ipairs(args.interrupts) do
          local ok_add, err_add = pcall(function() sch.add_interrupt(intr) end)
          if ok_add then
            interrupts_set = interrupts_set + 1
          else
            interrupts_error = tostring(err_add)
          end
        end
        interrupts_ok = (interrupts_set == #args.interrupts)
        if interrupts_ok then interrupts_error = nil end
      end
    else
      interrupts_error = "无法获取列车时刻表"
    end
  end
  local station_limits_set = nil
  if type(args.station_limits) == "table" and #args.station_limits > 0 then
    station_limits_set = 0
    for _, t in ipairs(args.station_limits) do
      if apply_station_limit(surf, force, t) then
        station_limits_set = station_limits_set + 1
      end
    end
  elseif args.station_pos ~= nil then
    local t = {
      pos = args.station_pos,
      limit = args.trains_limit,
      clear_limit = args.clear_trains_limit,
      set_trains_limit = args.set_trains_limit,
      signal = args.trains_limit_signal,
    }
    station_limits_set = apply_station_limit(surf, force, t) and 1 or 0
  end
  if args.auto ~= nil then
    tr.manual_mode = not args.auto
  end
  return {
    ok = true,
    train_id = tr.id,
    carriages = #tr.carriages,
    cargo_wagons = #tr.cargo_wagons,
    fluid_wagons = #(tr.fluid_wagons or {}),
    fueled = fueled,
    fuel_requested = fuel_requested,
    manual_mode = tr.manual_mode,
    state = TRAIN_STATE_NAME[tr.state] or tostring(tr.state),
    has_path = tr.has_path,
    group = train_group,
    interrupts_set = interrupts_set,
    interrupts_ok = interrupts_ok,
    interrupts_error = interrupts_error,
    station_limits_set = station_limits_set,
  }
end

--- 查询地表上全部列车与车站状态。
function T.trains_status(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force(args.force)
  local trains = {}
  local list = game.train_manager.get_trains { surface = surf, force = force }
  for _, tr in pairs(list) do
    if tr.valid then
      local stops = {}
      local ok_s, sch = pcall(function() return tr.get_schedule() end)
      if ok_s and sch and sch.valid then
        local ok_r, recs = pcall(function() return sch.get_records() end)
        for _, rec in pairs((ok_r and recs) or {}) do
          if rec.station then stops[#stops + 1] = rec.station end
        end
      end
      local fuel_min = train_fuel_min(tr)
      local ok_fl, fluids = pcall(function() return tr.get_fluid_contents() end)
      local fluid_map = (ok_fl and type(fluids) == "table") and fluids or {}
      local p = tr.front_stock and tr.front_stock.position or { x = 0, y = 0 }
      trains[#trains + 1] = {
        id = tr.id,
        state = TRAIN_STATE_NAME[tr.state] or tostring(tr.state),
        speed = util.round(tr.speed, 3),
        manual = tr.manual_mode,
        station = tr.station and tr.station.backer_name or nil,
        group = train_group_of(tr),
        interrupts = train_interrupts_count(tr),
        carriages = #tr.carriages,
        cargo_wagons = #tr.cargo_wagons,
        fluid_wagons = #(tr.fluid_wagons or {}),
        contents = util.contents_to_map(tr.get_contents()),
        fluids = fluid_map,
        fuel_min = fuel_min,
        stops = stops,
        pos = { x = util.round(p.x, 1), y = util.round(p.y, 1) },
      }
    end
  end
  local stops = {}
  for _, st in pairs(surf.find_entities_filtered { type = "train-stop", force = force }) do
    stops[#stops + 1] = {
      name = st.backer_name,
      pos = { x = st.position.x, y = st.position.y },
      dir = st.direction,
      trains = st.trains_count,
      limit = st.trains_limit,
    }
  end
  return { trains = trains, stops = stops }
end

--- 按站名聚合全地表铁路网车站（[L] ... / [U] ... / [Refuel] 等）、动态限车、在途/停靠列车与低燃料告警。
--- args: { surface=..., force=..., low_fuel_threshold=20 }
function T.rail_network_summary(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force(args.force)
  local fuel_thresh = (type(args.low_fuel_threshold) == "number" and args.low_fuel_threshold >= 0)
    and args.low_fuel_threshold or 20

  local by_name = {}
  local totals = {
    stops = 0,
    load_stops = 0,
    unload_stops = 0,
    refuel_stops = 0,
    other_stops = 0,
    trains = 0,
    auto_trains = 0,
    manual_trains = 0,
    stopped_trains = 0,
    incoming_trains = 0,
    no_path_trains = 0,
    destination_full_trains = 0,
    low_fuel_trains = 0,
  }

  for _, st in pairs(surf.find_entities_filtered { type = "train-stop", force = force }) do
    if st.valid then
      local name = st.backer_name or ""
      local kind = station_kind(name)
      totals.stops = totals.stops + 1
      if kind == "load" then totals.load_stops = totals.load_stops + 1
      elseif kind == "unload" then totals.unload_stops = totals.unload_stops + 1
      elseif kind == "refuel" then totals.refuel_stops = totals.refuel_stops + 1
      else totals.other_stops = totals.other_stops + 1 end

      local tc = st.trains_count or 0
      local lim = clean_trains_limit(st.trains_limit)
      local dyn = false
      local sig_name = nil
      pcall(function()
        local cb = st.get_control_behavior()
        if cb then
          dyn = cb.set_trains_limit == true
          local sig = cb.trains_limit_signal
          if sig and sig.name then sig_name = sig.name end
        end
      end)
      local stopped_tr = nil
      local ok_st, st_tr = pcall(function() return st.get_stopped_train() end)
      if ok_st and st_tr and st_tr.valid then stopped_tr = st_tr end
      local stopped_n = stopped_tr and 1 or 0
      local incoming_n = math.max(0, tc - stopped_n)
      totals.stopped_trains = totals.stopped_trains + stopped_n
      totals.incoming_trains = totals.incoming_trains + incoming_n

      local grp = by_name[name]
      if not grp then
        grp = {
          name = name,
          kind = kind,
          station_count = 0,
          trains_limit = 0,
          finite_trains_limit = 0,
          has_unlimited = false,
          finite_stops = 0,
          unlimited_stops = 0,
          dynamic_stops = 0,
          trains_count = 0,
          stopped_trains = 0,
          incoming_trains = 0,
          stops = {},
        }
        by_name[name] = grp
      end
      grp.station_count = grp.station_count + 1
      if lim ~= nil then
        grp.finite_stops = grp.finite_stops + 1
        grp.finite_trains_limit = grp.finite_trains_limit + lim
        if grp.trains_limit ~= nil then
          grp.trains_limit = grp.trains_limit + lim
        end
      else
        grp.unlimited_stops = grp.unlimited_stops + 1
        grp.has_unlimited = true
        grp.trains_limit = nil
      end
      if dyn then grp.dynamic_stops = grp.dynamic_stops + 1 end
      grp.trains_count = grp.trains_count + tc
      grp.stopped_trains = grp.stopped_trains + stopped_n
      grp.incoming_trains = grp.incoming_trains + incoming_n
      grp.stops[#grp.stops + 1] = {
        pos = { x = util.round(st.position.x, 1), y = util.round(st.position.y, 1) },
        dir = st.direction,
        trains_count = tc,
        trains_limit = lim,
        dynamic_limit = dyn,
        limit_signal = sig_name,
        stopped = stopped_tr ~= nil,
        stopped_train_id = stopped_tr and stopped_tr.id or nil,
        incoming = incoming_n,
      }
    end
  end

  local station_groups = {}
  for _, name in ipairs(util.sorted_keys(by_name)) do
    station_groups[#station_groups + 1] = by_name[name]
  end

  local train_groups = {}
  local low_fuel_alerts = {}
  local list = game.train_manager.get_trains { surface = surf, force = force }
  for _, tr in pairs(list) do
    if tr.valid then
      totals.trains = totals.trains + 1
      if tr.manual_mode then
        totals.manual_trains = totals.manual_trains + 1
      else
        totals.auto_trains = totals.auto_trains + 1
      end
      local st_name = TRAIN_STATE_NAME[tr.state] or tostring(tr.state)
      if st_name == "no_path" then
        totals.no_path_trains = totals.no_path_trains + 1
      elseif st_name == "destination_full" then
        totals.destination_full_trains = totals.destination_full_trains + 1
      end
      local grp = train_group_of(tr)
      if grp then
        train_groups[grp] = (train_groups[grp] or 0) + 1
      end
      local locos = train_locomotives(tr)
      if #locos > 0 then
        local fmin = train_fuel_min(tr)
        if fmin < fuel_thresh then
          local p = tr.front_stock and tr.front_stock.position or { x = 0, y = 0 }
          low_fuel_alerts[#low_fuel_alerts + 1] = {
            train_id = tr.id,
            fuel_min = fmin,
            threshold = fuel_thresh,
            state = st_name,
            group = grp,
            station = tr.station and tr.station.backer_name or nil,
            pos = { x = util.round(p.x, 1), y = util.round(p.y, 1) },
          }
        end
      end
    end
  end
  totals.low_fuel_trains = #low_fuel_alerts

  return {
    surface = surf.name,
    station_groups = station_groups,
    stations_by_name = by_name,
    train_groups = train_groups,
    low_fuel_alerts = low_fuel_alerts,
    totals = totals,
  }
end

return T

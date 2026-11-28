-- 太空平台（阶段 E2 + Track C 星际航行与小行星防线）：建平台、画虚影（含炮塔优先级/装弹/多过滤）、读防御与航行状态、设航线时刻表。
-- 平台的起步包和施工材料全走原生物流（发射井在机器人物流网里、自动为轨道上的平台请求物品）。

local util = require("modules.util")
local B = require("modules.builder")

local P = {}

local function inv_names(defs)
  local m = {}
  for k, v in pairs(defs) do m[v] = k end
  return m
end

local function find(name)
  for _, p in pairs(util.force().platforms) do
    if p.valid and p.name == name then return p end
  end
  return nil
end

local function state_name(p)
  return inv_names(defines.space_platform_state)[p.state] or tostring(p.state)
end

--- 打开发射井“自动为轨道上的平台请求物品”。positions 给了只改这几座（AI 建的），不给就不改
local function silo_requests(surf, force, positions)
  local out = {}
  for _, pos in ipairs(positions or {}) do
    local e = surf.find_entities_filtered { position = { pos[1], pos[2] }, type = "rocket-silo", force = force }[1]
    if e then
      e.use_transitional_requests = true
      out[#out + 1] = {
        x = e.position.x, y = e.position.y, logistic = e.logistic_network ~= nil or nil,
        target = e.transitional_request_target and e.transitional_request_target.name or nil,
      }
    end
  end
  return out
end

--- 新建平台（同名的已有就直接返回它）；顺带打开给定发射井的自动请求
function P.create(a)
  local force = util.force()
  local name = a.name
  if type(name) ~= "string" or name == "" then error("平台名不能为空") end
  local p = find(name)
  local created = false
  if not p then
    local pack = a.starter_pack or "space-platform-starter-pack"
    if not prototypes.item[pack] then error("没有起步包 " .. tostring(pack)) end
    p = force.create_space_platform { name = name, planet = a.planet or "nauvis", starter_pack = pack }
    if not p then error("新建平台失败") end
    created = true
  end
  local surf = util.surface(a.surface)
  return { index = p.index, name = p.name, state = state_name(p), created = created,
           silos = silo_requests(surf, force, a.silos) }
end

--- 在平台上放虚影：tiles = {{x, y}, ...}，entities = {{n, x, y, d, r, f, fs, am, pt, iu}, ...}。
--- 支持机械臂单/多过滤、炮塔弹药 insert_plan、炮塔小行星目标优先级（pt / iu），全 pcall 保护。
function P.ghosts(a)
  local p = find(a.name)
  if not p then error("没有平台 " .. tostring(a.name)) end
  if not (p.hub and p.hub.valid) then return { ready = false, state = state_name(p) } end
  local s, force = p.surface, p.force
  local tile = a.tile or "space-platform-foundation"
  local nt, ne, skip, fail = 0, 0, 0, {}
  for _, t in ipairs(a.tiles or {}) do
    local x, y = t[1], t[2]
    local pos = { x + 0.5, y + 0.5 }
    if s.get_tile(x, y).name == tile or s.count_entities_filtered { position = pos, name = "tile-ghost", limit = 1 } > 0 then
      skip = skip + 1
    else
      local g = s.create_entity { name = "tile-ghost", inner_name = tile, position = pos, force = force }
      if g then nt = nt + 1 else fail[#fail + 1] = { "tile", x, y } end
    end
  end
  for _, e in ipairs(a.entities or {}) do
    local name, x, y = e.n, e.x, e.y
    if not prototypes.entity[name] then error("实体名无效: " .. tostring(name)) end
    local have = s.find_entities_filtered { position = { x, y }, force = force }
    local dup = false
    for _, h in pairs(have) do
      if h.name == name or (h.type == "entity-ghost" and h.ghost_name == name) then dup = true end
    end
    if dup then
      skip = skip + 1
    else
      local g = s.create_entity { name = "entity-ghost", inner_name = name, position = { x, y },
                                  direction = util.parse_direction(e.d), force = force, recipe = e.r }
      if g then
        if e.f then
          pcall(function()
            g.use_filters = true
            g.set_filter(1, e.f)
          end)
        elseif type(e.fs) == "table" then
          pcall(function()
            g.use_filters = true
            for idx, fn in ipairs(e.fs) do g.set_filter(idx, fn) end
          end)
        end
        if type(e.pt) == "table" then
          pcall(function()
            for idx, tgt in ipairs(e.pt) do
              if prototypes.entity[tgt] then
                g.set_priority_target(idx, tgt)
              end
            end
          end)
        end
        if e.sp then
          pcall(function() g.inserter_spoil_priority = e.sp end)
        end
        if e.iu then
          pcall(function() g.ignore_unprioritised_targets = true end)
        end
        if type(e.am) == "table" and e.am.i and e.am.n then
          pcall(function()
            g.insert_plan = { { id = { name = e.am.i }, items = { in_inventory = {
              { inventory = defines.inventory.turret_ammo, stack = 0, count = math.floor(e.am.n) } } } } }
          end)
        end
        ne = ne + 1
      else
        fail[#fail + 1] = { name, x, y }
      end
    end
  end
  return { ready = true, tiles = nt, entities = ne, skipped = skip, failed = fail,
           request_missing = p.hub.request_missing_construction_materials }
end

--- 设置太空平台星际航线时刻表（2.1 LuaSchedule set_records / add_record / schedule 全兼容）与暂停/启航状态。
--- args: { name, records = { { station = "vulcanus", wait_conditions = {...} }, ... }, paused = false }
function P.set_schedule(a)
  local p = find(a.name)
  if not p then error("没有平台 " .. tostring(a.name)) end
  local recs = (type(a.records) == "table" and a.records) or (type(a.schedule) == "table" and a.schedule) or nil
  local set_ok = false
  if recs and #recs > 0 then
    local ok_g, sch = pcall(function() return p.get_schedule() end)
    if ok_g and sch and sch.valid then
      if pcall(function() sch.set_records(recs) end) then
        set_ok = true
      elseif pcall(function()
        sch.clear_records()
        for _, r in ipairs(recs) do sch.add_record(r) end
      end) then
        set_ok = true
      end
    end
    if not set_ok then
      if pcall(function() p.schedule = { current = 1, records = recs } end) then
        set_ok = true
      else
        error("设置平台航线失败（2.1 LuaSpacePlatform 时刻表接口拒绝该记录）")
      end
    end
  end
  if a.paused ~= nil then
    pcall(function() p.paused = a.paused and true or false end)
  end
  local paused = nil
  pcall(function() paused = p.paused end)
  local n_set = set_ok and #(recs or {}) or 0
  return {
    ok = true,
    name = p.name,
    state = state_name(p),
    location = p.space_location and p.space_location.name or nil,
    paused = paused,
    records_set = n_set,
    stops = n_set,
  }
end

--- 平台状态：阶段、位置、航速、航线、地基/虚影/建筑数、炮塔与弹药/推进器/受损统计、枢纽库存、收集器状态、发射井请求目标
function P.status(a)
  local force = util.force()
  local p = a.name and find(a.name)
  local list = {}
  for _, q in pairs(force.platforms) do
    if q.valid then list[#list + 1] = q.name end
  end
  local out = { platforms = list, rockets_launched = force.rockets_launched }
  if not p then
    out.exists = false
    return out
  end
  out.exists = true
  out.index = p.index
  out.state = state_name(p)
  out.location = p.space_location and p.space_location.name or nil
  pcall(function() out.speed = util.round(p.speed or 0, 2) end)
  pcall(function() out.paused = p.paused end)
  pcall(function()
    if p.space_connection then out.connection = p.space_connection.name end
  end)
  pcall(function()
    local ok_g, sch = pcall(function() return p.get_schedule() end)
    if not (ok_g and sch) then ok_g, sch = pcall(function() return p.schedule end) end
    if ok_g and sch then
      local ok_r, recs = pcall(function() return sch.get_records() end)
      if not (ok_r and type(recs) == "table") then ok_r, recs = pcall(function() return sch.records end) end
      if ok_r and type(recs) == "table" then
        local stops = {}
        for _, r in pairs(recs) do
          if r.station then stops[#stops + 1] = r.station end
        end
        out.schedule = stops
      end
    end
  end)
  out.hub = (p.hub and p.hub.valid) or false
  if out.hub then
    local s = p.surface
    out.foundation = s.count_tiles_filtered { name = "space-platform-foundation" }
    out.tile_ghosts = s.count_entities_filtered { name = "tile-ghost" }
    out.entity_ghosts = s.count_entities_filtered { name = "entity-ghost" }
    local ents, coll = {}, {}
    local tur = { gun = 0, rocket = 0, railgun = 0, laser = 0, tesla = 0, low_ammo = 0, damaged = 0 }
    local thrusters, damaged = 0, 0
    local st = inv_names(defines.entity_status)
    for _, e in pairs(s.find_entities_filtered { force = p.force }) do
      if e.type ~= "entity-ghost" and e.type ~= "tile-ghost" then
        ents[e.name] = (ents[e.name] or 0) + 1
        if e.is_entity_with_health and e.health and e.max_health and e.health < e.max_health then
          damaged = damaged + 1
        end
      end
      if e.type == "asteroid-collector" then
        local k = st[e.status] or tostring(e.status)
        coll[k] = (coll[k] or 0) + 1
      elseif e.type == "thruster" then
        thrusters = thrusters + 1
      elseif e.type == "ammo-turret" or e.type == "electric-turret" then
        if e.name == "gun-turret" then tur.gun = tur.gun + 1
        elseif e.name == "rocket-turret" then tur.rocket = tur.rocket + 1
        elseif e.name == "railgun-turret" then tur.railgun = tur.railgun + 1
        elseif e.name == "tesla-turret" then tur.tesla = tur.tesla + 1
        else tur.laser = tur.laser + 1 end
        if e.type == "ammo-turret" then
          local inv = e.get_inventory(defines.inventory.turret_ammo)
          local c = inv and inv.get_item_count() or 0
          local low_lim = e.name == "railgun-turret" and 3 or 10
          if c < low_lim then tur.low_ammo = tur.low_ammo + 1 end
        end
        if e.health and e.max_health and e.health < e.max_health then tur.damaged = tur.damaged + 1 end
      end
    end
    out.entities = ents
    out.collectors = coll
    out.turrets = tur
    out.thrusters = thrusters
    out.damaged = damaged
    local items = {}
    for _, it in pairs(p.hub.get_inventory(defines.inventory.hub_main).get_contents()) do
      items[it.name] = (items[it.name] or 0) + it.count
    end
    out.hub_items = items
    out.weight = p.weight
  end
  local surf = util.surface(a.surface)
  local silos = {}
  for _, pos in ipairs(a.silos or {}) do
    local e = surf.find_entities_filtered { position = { pos[1], pos[2] }, type = "rocket-silo", force = force }[1]
    if e then
      local rs = inv_names(defines.rocket_silo_status)
      silos[#silos + 1] = {
        x = e.position.x, y = e.position.y, status = rs[e.rocket_silo_status], parts = e.rocket_parts,
        auto = e.use_transitional_requests,
        target = e.transitional_request_target and e.transitional_request_target.name or nil,
      }
    end
  end
  out.silos = silos
  return out
end

--- 补给站的物流网：网里有没有起步包、各物品数、机器人数（看机器人送货是不是卡住）
function P.network(a)
  local surf = util.surface(a.surface)
  local out, seen = {}, {}
  for _, pos in ipairs(a.roboports or {}) do
    local r = surf.find_entities_filtered { position = { pos[1], pos[2] }, name = "roboport", force = util.force() }[1]
    local net = r and r.logistic_network
    if net and seen[net.network_id] then
      -- 同一张网只报一次
    elseif net then
      seen[net.network_id] = true
      local items = {}
      for _, it in pairs(net.get_contents()) do items[it.name] = (items[it.name] or 0) + it.count end
      out[#out + 1] = { x = r.position.x, y = r.position.y, robots = net.all_logistic_robots,
                        idle = net.available_logistic_robots, items = items, cells = #net.cells }
    else
      out[#out + 1] = { x = pos[1], y = pos[2], missing = r == nil, no_network = r ~= nil }
    end
  end
  return out
end

--- 地面上的货运着陆台（一颗星最多一个）：位置、库存、物流请求
local function pad_info(pad)
  local items = {}
  for _, it in pairs(pad.get_inventory(defines.inventory.cargo_landing_pad_main).get_contents()) do
    items[it.name] = (items[it.name] or 0) + it.count
  end
  local req = {}
  local secs = pad.get_logistic_sections()
  if secs and secs.sections[1] then
    for _, f in pairs(secs.sections[1].filters) do
      if f.value and f.value.name then
        req[#req + 1] = { item = f.value.name, min = f.min, from = f.import_from and f.import_from.name or nil }
      end
    end
  end
  return { x = pad.position.x, y = pad.position.y, items = items, requests = req,
           ai = B.is_ai_built(pad) }
end

function P.landing_pads(a)
  local surf = util.surface(a.surface)
  local out = {}
  for _, pad in pairs(surf.find_entities_filtered { name = "cargo-landing-pad", force = util.force() }) do
    out[#out + 1] = pad_info(pad)
  end
  return { pads = out }
end

--- 给着陆台设物流请求：items = {物品 = min}，从 planet 轨道上的平台进口。
function P.landing_request(a)
  local surf = util.surface(a.surface)
  local out = {}
  for _, pos in ipairs(a.pads or {}) do
    local pad = surf.find_entities_filtered { position = { pos[1], pos[2] }, name = "cargo-landing-pad",
                                               force = util.force() }[1]
    if not pad then
      out[#out + 1] = { x = pos[1], y = pos[2], missing = true }
    else
      local secs = pad.get_logistic_sections()
      local sec = secs.sections[1] or secs.add_section()
      for item, n in pairs(a.items or {}) do
        if not prototypes.item[item] then error("物品名无效: " .. tostring(item)) end
        local slot = nil
        local used = {}
        for i, f in pairs(sec.filters) do
          used[i] = true
          if f.value and f.value.name == item then slot = i end
        end
        if not slot then
          slot = 1
          while used[slot] do slot = slot + 1 end
        end
        sec.set_slot(slot, { value = { name = item, quality = "normal" }, min = n, import_from = a.planet or "nauvis" })
      end
      out[#out + 1] = pad_info(pad)
    end
  end
  return { pads = out }
end

--- 给太空平台枢纽设跨星物流请求：从 planet 轨道进口 items = {物品 = min}。
--- args: { name, planet, items = { [item] = min_count }, clear_group = optional_group_name }
function P.set_requests(a)
  local p = find(a.name)
  if not p then error("没有平台 " .. tostring(a.name)) end
  if not (p.hub and p.hub.valid) then
    return { ok = false, name = p.name, reason = "平台枢纽尚未建成", state = state_name(p) }
  end
  local planet = a.planet or "nauvis"
  local secs = p.hub.get_logistic_sections()
  if not secs then
    local ok_pt, pt = pcall(function() return p.hub.get_requester_point() end)
    if ok_pt and pt then secs = pt end
  end
  if not secs then
    error("平台枢纽不支持物流请求分组")
  end
  local sec = nil
  if type(a.clear_group) == "string" and a.clear_group ~= "" then
    for _, s in pairs(secs.sections or {}) do
      if s.group == a.clear_group then
        sec = s
        break
      end
    end
    if sec then
      for i, _ in pairs(sec.filters or {}) do
        pcall(function() sec.clear_slot(i) end)
      end
    else
      sec = secs.add_section(a.clear_group)
    end
  else
    sec = secs.sections[1] or secs.add_section()
  end
  if not sec then error("无法创建平台物流请求分组") end
  local n_set = 0
  local set_map = {}
  for item, n in pairs(a.items or {}) do
    if not prototypes.item[item] then error("物品名无效: " .. tostring(item)) end
    local cnt = math.floor(tonumber(n) or 0)
    if cnt > 0 then
      local slot = nil
      local used = {}
      for i, f in pairs(sec.filters or {}) do
        used[i] = true
        if f.value and f.value.name == item then slot = i end
      end
      if not slot then
        slot = 1
        while used[slot] do slot = slot + 1 end
      end
      sec.set_slot(slot, { value = { name = item, quality = "normal" }, min = cnt, import_from = planet })
      n_set = n_set + 1
      set_map[item] = cnt
    end
  end
  return { ok = true, name = p.name, planet = planet, count = n_set, items = set_map }
end

return P

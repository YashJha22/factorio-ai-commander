-- 扫描器：矿点聚类、水源岸线、占用栅格（给 Python A* 自动连接器用）、电力满足率估算、
-- 产量统计、总线饱和度采样、原型导出，以及存量工厂感知（产能审计、取料点、地图协作标签）。
-- 本模块不保存可变的模块级状态；电力采样缓存放在 storage.power_sample。

local util = require("modules.util")

local S = {}

local MAX_RADIUS = 512
local NATURAL_TYPES = { tree = true, ["simple-entity"] = true }
local NATURAL_OBSTACLES = { ["fulgoran-ruin-attractor"] = true }
local SOLID_RESOURCE_CATS = { ["basic-solid"] = true, ["hard-solid"] = true }

local function tile_fluid_name(proto)
  if not proto then return nil end
  local ok, fl = pcall(function() return proto.fluid end)
  if not ok or not fl then return nil end
  if type(fl) == "string" then return fl end
  local ok2, n = pcall(function() return fl.name end)
  return ok2 and n or nil
end

local function tile_layers(proto)
  if not proto then return {} end
  local ok, cm = pcall(function() return proto.collision_mask end)
  if ok and type(cm) == "table" and type(cm.layers) == "table" then return cm.layers end
  return {}
end

local function tile_supports_rail_support(name, layers, fluid)
  if layers["lava_tile"] or layers["rail_support"] or layers["rail"] or fluid == "lava" or name == "lava" or name == "lava-hot" then
    return false
  end
  if name == "oil-ocean-deep" then return false end
  if name == "oil-ocean-shallow" or name == "oil-ocean-shallow-2" or name == "ammoniacal-ocean"
      or name == "ammoniacal-ocean-2" or name == "brash-ice" then
    return true
  end
  local rs = prototypes.entity["rail-support"]
  if rs then
    local ok, rm = pcall(function() return rs.collision_mask and rs.collision_mask.layers end)
    if ok and type(rm) == "table" then
      for layer, _ in pairs(rm) do
        if layers[layer] then return false end
      end
      return true
    end
  end
  return not layers["water_tile"]
end

--- Space Age 地形格分类：
---   L 岩浆   O 浅油海(可放高架桥墩)   D 深油海   I 氨海/碎冰(可放高架桥墩)
---   M 可融化冰面(需铺 concrete，不可直放管/建筑)   W Gleba 湿地   ~ 普通水
local function classify_tile_char(tile, extended)
  local name = tile.name
  if name == "out-of-map" then return "X" end
  local proto = tile.prototype
  local layers = tile_layers(proto)
  local fl = tile_fluid_name(proto)
  if layers["water_tile"] or layers["lava_tile"] then
    if not extended then return "~" end
    if layers["lava_tile"] or fl == "lava" or name == "lava" or name == "lava-hot" then return "L" end
    if fl == "heavy-oil" or string.sub(name, 1, 10) == "oil-ocean-" then
      return tile_supports_rail_support(name, layers, fl) and "O" or "D"
    end
    if fl == "ammoniacal-solution" or name == "ammoniacal-ocean" or name == "ammoniacal-ocean-2" or name == "brash-ice" then
      return "I"
    end
    if string.sub(name, 1, 8) == "wetland-" then return "W" end
    return "~"
  end
  if layers.meltable then return "M" end
  return "."
end

local function clamp_radius(r, default)
  r = tonumber(r) or default
  if r > MAX_RADIUS then r = MAX_RADIUS end
  if r < 1 then r = 1 end
  return r
end

---------------------------------------------------------------------------
-- 矿点聚类：按 cell×cell 网格汇总，再做 8 邻接连通分量
---------------------------------------------------------------------------

function S.resources(args)
  local surf = util.surface(args.surface)
  local center = util.pos(args.center or { 0, 0 })
  local radius = clamp_radius(args.radius, 128)
  local cell = math.max(2, math.floor(tonumber(args.cell) or 8))
  local origin = args.origin and util.pos(args.origin) or center
  local ents = surf.find_entities_filtered { area = util.area_around(center, radius), type = "resource", name = args.names }
  if args.include_plants or args.plants then
    local plants = surf.find_entities_filtered { area = util.area_around(center, radius), type = "plant", name = args.names }
    for _, pe in pairs(plants) do ents[#ents + 1] = pe end
  end

  -- name -> "cx:cy" -> { amount, n, sx, sy }
  local grid = {}
  for _, e in pairs(ents) do
    local p = e.position
    local cx, cy = math.floor(p.x / cell), math.floor(p.y / cell)
    local g = grid[e.name]
    if not g then g = {}; grid[e.name] = g end
    local k = cx .. ":" .. cy
    local c = g[k]
    if not c then c = { cx = cx, cy = cy, amount = 0, n = 0, sx = 0, sy = 0 }; g[k] = c end
    local a = (e.type == "resource" and e.amount) or 1
    c.amount = c.amount + a
    c.n = c.n + 1
    c.sx = c.sx + p.x * a
    c.sy = c.sy + p.y * a
  end

  local clusters = {}
  for name, g in pairs(grid) do
    local seen = {}
    for k, c in pairs(g) do
      if not seen[k] then
        -- 广度优先合并相邻网格
        local stack = { c }
        seen[k] = true
        local acc = { amount = 0, n = 0, sx = 0, sy = 0, x1 = c.cx, y1 = c.cy, x2 = c.cx, y2 = c.cy }
        while #stack > 0 do
          local cur = table.remove(stack)
          acc.amount = acc.amount + cur.amount
          acc.n = acc.n + cur.n
          acc.sx = acc.sx + cur.sx
          acc.sy = acc.sy + cur.sy
          if cur.cx < acc.x1 then acc.x1 = cur.cx end
          if cur.cy < acc.y1 then acc.y1 = cur.cy end
          if cur.cx > acc.x2 then acc.x2 = cur.cx end
          if cur.cy > acc.y2 then acc.y2 = cur.cy end
          for dx = -1, 1 do
            for dy = -1, 1 do
              local nk = (cur.cx + dx) .. ":" .. (cur.cy + dy)
              local nc = g[nk]
              if nc and not seen[nk] then
                seen[nk] = true
                stack[#stack + 1] = nc
              end
            end
          end
        end
        local cxw = acc.amount > 0 and acc.sx / acc.amount or (acc.x1 + acc.x2 + 1) * cell / 2
        local cyw = acc.amount > 0 and acc.sy / acc.amount or (acc.y1 + acc.y2 + 1) * cell / 2
        local cpos = { x = util.round(cxw, 1), y = util.round(cyw, 1) }
        clusters[#clusters + 1] = {
          resource = name,
          center = cpos,
          amount = acc.amount,
          tiles = acc.n,
          box = { acc.x1 * cell, acc.y1 * cell, (acc.x2 + 1) * cell, (acc.y2 + 1) * cell },
          dist = util.round(util.dist(cpos, origin), 1),
        }
      end
    end
  end
  table.sort(clusters, function(a, b)
    if a.dist ~= b.dist then return a.dist < b.dist end
    return a.resource < b.resource
  end)
  local limit = tonumber(args.limit) or 24
  local out = {}
  for i = 1, math.min(limit, #clusters) do out[i] = clusters[i] end
  return { clusters = out, total_clusters = #clusters, scanned = #ents }
end

---------------------------------------------------------------------------
-- 资源实体列表（原油井这类流体资源：每口井一个实体，要逐个放抽油机）
---------------------------------------------------------------------------

-- 让 center 周围 chunks 格区块半径内还没生成的区块立刻生成（新地图只生成了出生点附近，远处矿点扫不到）
function S.generate_chunks(args)
  local surf = util.surface(args.surface)
  local center = util.pos(args.center or { 0, 0 })
  local r = math.floor(tonumber(args.chunks) or 8)
  if r < 1 then r = 1 end
  if r > 16 then r = 16 end
  local cx, cy = math.floor(center.x / 32), math.floor(center.y / 32)
  local missing = 0
  for dx = -r, r do
    for dy = -r, r do
      if not surf.is_chunk_generated({ cx + dx, cy + dy }) then missing = missing + 1 end
    end
  end
  if missing > 0 then
    surf.request_to_generate_chunks(center, r)
    surf.force_generate_chunk_requests()
  end
  return { missing = missing, chunks = r }
end

function S.resource_entities(args)
  local surf = util.surface(args.surface)
  local area = util.area(args.area)
  local w = area.right_bottom.x - area.left_top.x
  local h = area.right_bottom.y - area.left_top.y
  if w <= 0 or h <= 0 or w * h > 1048576 then error("区域必须非空且不超过 1024x1024") end
  local limit = math.min(tonumber(args.limit) or 400, 2000)
  local out = {}
  for _, e in pairs(surf.find_entities_filtered { area = area, type = "resource", name = args.name }) do
    if #out >= limit then break end
    out[#out + 1] = { name = e.name, x = e.position.x, y = e.position.y, amount = e.amount }
  end
  return { entities = out }
end

---------------------------------------------------------------------------
-- 水源：找有陆地相邻的水格（岸线），按 16 格聚类返回候选点
---------------------------------------------------------------------------

-- 还没生成的区块读出来是 out-of-map，它也带 water_tile 碰撞层：不算水（否则未探索区的边缘会被当成岸线放抽水泵）
local function find_liquid_tiles(surf, area)
  local ok, tiles = pcall(function() return surf.find_tiles_filtered { area = area, collision_mask = "water_tile" } end)
  if not ok then
    tiles = surf.find_tiles_filtered { area = area, name = { "water", "deepwater", "water-green", "deepwater-green", "water-shallow", "water-mud" } }
  end
  local out = {}
  local seen = {}
  for _, t in pairs(tiles) do
    if t.name ~= "out-of-map" then
      local p = t.position
      seen[p.x .. ":" .. p.y] = true
      out[#out + 1] = t
    end
  end
  -- 兼容只带 lava_tile 不带 water_tile 的岩浆块
  local okl, ltiles = pcall(function() return surf.find_tiles_filtered { area = area, collision_mask = "lava_tile" } end)
  if okl and ltiles then
    for _, t in pairs(ltiles) do
      local p = t.position
      local k = p.x .. ":" .. p.y
      if t.name ~= "out-of-map" and not seen[k] then
        seen[k] = true
        out[#out + 1] = t
      end
    end
  end
  return out
end

local function scan_shores(args, default_fluid)
  local surf = util.surface(args.surface)
  local center = util.pos(args.center or { 0, 0 })
  local radius = clamp_radius(args.radius, 128)
  local want_fluid = args.fluid
  if want_fluid == nil then want_fluid = default_fluid end
  local all_tiles = find_liquid_tiles(surf, util.area_around(center, radius))
  local water = {}
  local matched = {}
  local fluids = {}
  for _, t in pairs(all_tiles) do
    local p = t.position
    local fl = tile_fluid_name(t.prototype)
    if fl then fluids[fl] = (fluids[fl] or 0) + 1 end
    water[p.x .. ":" .. p.y] = true
    if (want_fluid == nil and fl ~= nil) or (want_fluid ~= nil and fl == want_fluid) then
      matched[#matched + 1] = { tile = t, fluid = fl }
    end
  end
  local bins = {}
  for _, item in ipairs(matched) do
    local t = item.tile
    local p = t.position
    local fl = item.fluid
    -- 岸线：四邻里有非液体格
    local shore = not (water[(p.x + 1) .. ":" .. p.y] and water[(p.x - 1) .. ":" .. p.y]
      and water[p.x .. ":" .. (p.y + 1)] and water[p.x .. ":" .. (p.y - 1)])
    if shore then
      local k = (fl or "") .. ":" .. math.floor(p.x / 16) .. ":" .. math.floor(p.y / 16)
      local b = bins[k]
      local d2 = util.dist2(p, center)
      if not b then
        bins[k] = { pos = { x = p.x + 0.5, y = p.y + 0.5 }, n = 1, d2 = d2, fluid = fl, tile = t.name }
      else
        b.n = b.n + 1
        if d2 < b.d2 then b.d2 = d2; b.pos = { x = p.x + 0.5, y = p.y + 0.5 }; b.tile = t.name end
      end
    end
  end
  local arr = {}
  for _, b in pairs(bins) do
    arr[#arr + 1] = { pos = b.pos, shore_tiles = b.n, dist = util.round(math.sqrt(b.d2), 1), fluid = b.fluid, tile = b.tile }
  end
  table.sort(arr, function(a, b) return a.dist < b.dist end)
  local out = {}
  for i = 1, math.min(tonumber(args.limit) or 8, #arr) do out[i] = arr[i] end
  return { water_tiles = #matched, total_liquid_tiles = #all_tiles, fluids = fluids, shores = out }
end

--- 水源岸线：默认只返回真正可抽水（fluid == "water"）的岸线，避免把岩浆/油海/氨海误报为水源；
--- 传 args.fluid 可查指定流体（"lava" / "heavy-oil" / "ammoniacal-solution"）。
function S.water(args)
  return scan_shores(args or {}, "water")
end

--- 全星球流体岸线：不传 fluid 返回所有近海流体（水、岩浆、重油海、氨海）并带 fluid 标签。
function S.fluid_shores(args)
  return scan_shores(args or {}, nil)
end

---------------------------------------------------------------------------
-- 占用栅格：给 Python 端选址与 A* 曼哈顿布线用
--   .  空地      T 树/石（可清）   ~ 水      R 矿（可建，矿不阻挡建筑）
--   H 人类建筑  A AI 建筑         X 其他阵营/悬崖等不可清障碍
--   belt 详情另外列出（位置、方向、物品）
---------------------------------------------------------------------------

function S.is_ai_built(e)
  local un = e.unit_number
  if un ~= nil then return storage.ai_built ~= nil and storage.ai_built[un] ~= nil end
  local map = storage.ai_built_pos
  if not map then return false end
  local p = e.position
  local base = e.name .. "@" .. p.x .. "," .. p.y
  local sidx = e.surface and e.surface.index
  if sidx ~= nil and map[tostring(sidx) .. ":" .. base] ~= nil then return true end
  return map[base] ~= nil
end

function S.area_grid(args)
  local surf = util.surface(args.surface)
  local area = util.area(args.area)
  local x0, y0 = math.floor(area.left_top.x), math.floor(area.left_top.y)
  local x1, y1 = math.ceil(area.right_bottom.x), math.ceil(area.right_bottom.y)
  local w, h = x1 - x0, y1 - y0
  if w <= 0 or h <= 0 or w * h > 65536 then error("区域必须非空且不超过 65536 格") end
  local force = util.force()
  local grid = {}
  for y = 1, h do
    local row = {}
    for x = 1, w do row[x] = "." end
    grid[y] = row
  end
  local function mark(box, ch, prio)
    local bx0 = math.max(x0, math.floor(box.left_top.x + 0.01))
    local by0 = math.max(y0, math.floor(box.left_top.y + 0.01))
    local bx1 = math.min(x1 - 1, math.ceil(box.right_bottom.x - 0.01) - 1)
    local by1 = math.min(y1 - 1, math.ceil(box.right_bottom.y - 0.01) - 1)
    for ty = by0, by1 do
      local row = grid[ty - y0 + 1]
      for tx = bx0, bx1 do
        local cur = row[tx - x0 + 1]
        if prio[cur] == nil or prio[cur] < prio[ch] then row[tx - x0 + 1] = ch end
      end
    end
  end
  local extended = args.extended and true or false
  local prio = {
    ["."] = 0, R = 1, M = 2, T = 3, A = 4, H = 5, X = 6,
    ["~"] = 7, L = 7, O = 7, D = 7, I = 7, W = 7,
  }
  local search = { left_top = { x = x0, y = y0 }, right_bottom = { x = x1, y = y1 } }
  for _, t in pairs(find_liquid_tiles(surf, search)) do
    local ch = classify_tile_char(t, extended)
    mark({ left_top = t.position, right_bottom = { x = t.position.x + 1, y = t.position.y + 1 } }, ch, prio)
  end
  -- Aquilo 可融化冰面（ice-rough / ice-smooth / ice-platform）：带 meltable 碰撞层，不可直放管/建筑，标 'M'（需铺 concrete）
  local okm, mtiles = pcall(function() return surf.find_tiles_filtered { area = search, collision_mask = "meltable" } end)
  if okm and mtiles then
    for _, t in pairs(mtiles) do
      if t.name ~= "out-of-map" then
        mark({ left_top = t.position, right_bottom = { x = t.position.x + 1, y = t.position.y + 1 } }, "M", prio)
      end
    end
  end
  -- 没生成的区块：不能建，按悬崖一类的硬障碍标
  for _, t in pairs(surf.find_tiles_filtered { area = search, name = "out-of-map" }) do
    mark({ left_top = t.position, right_bottom = { x = t.position.x + 1, y = t.position.y + 1 } }, "X", prio)
  end
  -- 2.1.24 实测：还没生成的区块里找不到任何地块（也不是 out-of-map），以前会被读成空地，选址和总线以为能建，
  -- 放的时候游戏又说放不下（只报 blocked）。整块标成硬障碍，指挥官要用先让游戏生成
  for cy = math.floor(y0 / 32), math.floor((y1 - 1) / 32) do
    for cx = math.floor(x0 / 32), math.floor((x1 - 1) / 32) do
      if not surf.is_chunk_generated({ cx, cy }) then
        mark({ left_top = { x = cx * 32, y = cy * 32 }, right_bottom = { x = cx * 32 + 32, y = cy * 32 + 32 } }, "X", prio)
      end
    end
  end
  local belts = {}
  for _, e in pairs(surf.find_entities_filtered { area = search }) do
    local ty = e.type
    if ty == "resource" then
      mark(e.bounding_box, "R", prio)
    elseif NATURAL_TYPES[ty] then
      mark(e.bounding_box, "T", prio)
    elseif ty == "cliff" or NATURAL_OBSTACLES[e.name] then
      mark(e.bounding_box, "X", prio)
    elseif e.force == force and e.force.name ~= "neutral" then
      if ty == "entity-ghost" then
        local tags = e.tags
        if tags and tags.fai_job then
          mark(e.bounding_box, "A", prio)
          local gty = e.ghost_type
          if (gty == "transport-belt" or gty == "underground-belt" or gty == "splitter") and #belts < 2000 then
            belts[#belts + 1] = {
              name = e.ghost_name, x = e.position.x, y = e.position.y, dir = e.direction,
              items = {}, ai = true,
            }
          end
        end
      elseif ty ~= "character" and ty ~= "item-entity" and ty ~= "character-corpse" then
        mark(e.bounding_box, S.is_ai_built(e) and "A" or "H", prio)
        if (ty == "transport-belt" or ty == "underground-belt" or ty == "splitter") and #belts < 2000 then
          local items = {}
          for li = 1, 2 do
            for name, n in pairs(util.contents_to_map(e.get_transport_line(li).get_contents())) do items[name] = (items[name] or 0) + n end
          end
          belts[#belts + 1] = {
            name = e.name, x = e.position.x, y = e.position.y, dir = e.direction,
            ug = ty == "underground-belt" and e.belt_to_ground_type or nil,
            items = items, ai = S.is_ai_built(e) or nil,
          }
        end
      end
    elseif ty ~= "character" and ty ~= "item-entity" and ty ~= "corpse" and ty ~= "character-corpse"
      and ty ~= "particle" and ty ~= "explosion" and ty ~= "smoke-with-trigger" and ty ~= "fire" and ty ~= "highlight-box" then
      mark(e.bounding_box, "X", prio)
    end
  end
  local rows = {}
  for y = 1, h do rows[y] = table.concat(grid[y]) end
  return { x0 = x0, y0 = y0, w = w, h = h, rows = rows, belts = belts }
end

--- 矿物分布：O 是目标矿，R 是别的固体矿（含 Vulcanus hard-solid 钨矿），. 是没矿。
--- 传 include_plants=true 或 ore 为植物名（yumako-tree / jellystem）时一并扫描 Gleba 植物。
function S.resource_grid(args)
  local surf = util.surface(args.surface)
  local area = util.area(args.area)
  local x0, y0 = math.floor(area.left_top.x), math.floor(area.left_top.y)
  local x1, y1 = math.ceil(area.right_bottom.x), math.ceil(area.right_bottom.y)
  local w, h = x1 - x0, y1 - y0
  if w <= 0 or h <= 0 or w * h > 65536 then error("区域必须非空且不超过 65536 格") end
  local grid = {}
  for y = 1, h do
    local row = {}
    for x = 1, w do row[x] = "." end
    grid[y] = row
  end
  local ore = args.ore
  local n, plant_n = 0, 0
  local categories = {}
  for _, e in pairs(surf.find_entities_filtered { area = { { x0, y0 }, { x1, y1 } }, type = "resource" }) do
    local tx, ty = math.floor(e.position.x) - x0 + 1, math.floor(e.position.y) - y0 + 1
    local cat = e.prototype.resource_category
    if tx >= 1 and tx <= w and ty >= 1 and ty <= h and SOLID_RESOURCE_CATS[cat] then
      categories[e.name] = cat
      if e.name == ore then
        grid[ty][tx] = "O"
        n = n + 1
      elseif grid[ty][tx] == "." then
        grid[ty][tx] = "R"
      end
    end
  end
  local want_plants = args.include_plants or args.plants or (ore and prototypes.entity[ore] and prototypes.entity[ore].type == "plant")
  if want_plants then
    for _, e in pairs(surf.find_entities_filtered { area = { { x0, y0 }, { x1, y1 } }, type = "plant" }) do
      local tx, ty = math.floor(e.position.x) - x0 + 1, math.floor(e.position.y) - y0 + 1
      if tx >= 1 and tx <= w and ty >= 1 and ty <= h then
        categories[e.name] = "plant"
        if e.name == ore then
          grid[ty][tx] = "O"
          n = n + 1
          plant_n = plant_n + 1
        elseif grid[ty][tx] == "." then
          grid[ty][tx] = "R"
        end
      end
    end
  end
  local rows = {}
  for y = 1, h do rows[y] = table.concat(grid[y]) end
  return { x0 = x0, y0 = y0, w = w, h = h, rows = rows, ore_tiles = n, plant_tiles = plant_n, categories = categories }
end

--- 点火：给区域里 AI 建的、燃料栏是空的烧煤建筑（锅炉、烧煤机械臂…）各放几块燃料。
--- 只在沙盒（instant）模式由指挥层调用；其他模式提示玩家或让 AI 角色自己放。
function S.kickstart_fuel(args)
  local surf = util.surface(args.surface)
  local item = args.item or "coal"
  local count = math.max(1, math.min(50, math.floor(tonumber(args.count) or 5)))
  local done = {}
  for _, e in pairs(surf.find_entities_filtered { area = util.area(args.area), force = util.force() }) do
    if S.is_ai_built(e) then
      local inv = e.get_fuel_inventory()
      if inv and inv.is_empty() and inv.can_insert({ name = item, count = count }) then
        local n = inv.insert({ name = item, count = count })
        if n > 0 then done[#done + 1] = { name = e.name, x = e.position.x, y = e.position.y, n = n } end
      end
    end
  end
  return { fueled = done }
end

---------------------------------------------------------------------------
-- 电力：按电网采样耗电机器，估算满足率
--   working -> 1；low_power -> 缓冲能量 / 缓冲容量；no_power -> 0；空闲类状态不计入
---------------------------------------------------------------------------

local CONSUMER_TYPES = {
  "assembling-machine", "furnace", "lab", "mining-drill", "inserter", "radar", "roboport",
  "beacon", "electric-turret", "pump", "rocket-silo",
}

local function refresh_power_sample(surf, force)
  local per_net = {}
  local nets = {}
  for _, e in pairs(surf.find_entities_filtered { force = force, type = CONSUMER_TYPES }) do
    if e.prototype.electric_energy_source_prototype then
      local nid = e.electric_network_id
      if nid then
        local list = per_net[nid]
        if not list then list = {}; per_net[nid] = list; nets[#nets + 1] = nid end
        if #list < 24 then list[#list + 1] = e end
      end
    end
  end
  storage.power_samples = storage.power_samples or {}
  storage.power_samples[surf.index] = { tick = game.tick, surface = surf.index, nets = nets, per_net = per_net }
end

function S.power(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  storage.power_samples = storage.power_samples or {}
  local ps = storage.power_samples[surf.index]
  if not ps or game.tick - ps.tick > 3600 or args.refresh then
    refresh_power_sample(surf, force)
    ps = storage.power_samples[surf.index]
  end
  local st = defines.entity_status
  local networks = {}
  local total_sum, total_n = 0, 0
  for _, nid in ipairs(ps.nets) do
    local sum, n, low = 0, 0, 0
    for _, e in ipairs(ps.per_net[nid]) do
      if e.valid then
        local s = e.status
        if s == st.working then
          sum = sum + 1; n = n + 1
        elseif s == st.low_power then
          local buf = e.electric_buffer_size
          local r = (buf and buf > 0) and math.min(1, e.energy / buf) or 0.5
          sum = sum + r; n = n + 1; low = low + 1
        elseif s == st.no_power then
          n = n + 1; low = low + 1
        end
      end
    end
    networks[#networks + 1] = { id = nid, satisfaction = n > 0 and sum / n or 1, sampled = n, low = low }
    total_sum = total_sum + sum
    total_n = total_n + n
  end
  -- 锅炉缺燃料时再加电站没用，单独报出来（只看燃煤锅炉，不算核电热交换器）
  local boilers, unfueled = 0, 0
  for _, b in ipairs(surf.find_entities_filtered{ name = "boiler", force = force }) do
    boilers = boilers + 1
    if b.status == st.no_fuel then unfueled = unfueled + 1 end
  end
  return {
    surface = surf.name,
    satisfaction = total_n > 0 and total_sum / total_n or 1,
    networks = networks,
    boilers = boilers,
    boilers_no_fuel = unfueled,
  }
end

--- 电力预算（瓦）：发电机组满载出力，和各电网上用电建筑满载耗电（不算常驻待机耗电）。
--- 蒸汽机受锅炉限制：Python 端按 min(蒸汽机, 锅炉×2 台蒸汽机) 算。
local BUDGET_GEN = {
  generator = true, ["solar-panel"] = true, ["burner-generator"] = true,
  ["fusion-generator"] = true, ["lightning-attractor"] = true,
}
local BUDGET_USE = {
  ["assembling-machine"] = true, furnace = true, inserter = true, ["mining-drill"] = true, lab = true,
  pump = true, beacon = true, radar = true, ["rocket-silo"] = true, roboport = true, ["electric-turret"] = true,
  ["agricultural-tower"] = true, ["fusion-reactor"] = true,
}
local function proto_num(pr, getter, field, q)
  local ok, v = pcall(function() return pr[getter](q) end)
  if ok and type(v) == "number" then return v end
  ok, v = pcall(function() return pr[field] end)
  if ok and type(v) == "number" then return v end
  return 0
end
function S.power_budget(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local gen = {}
  local use_w, n_use = 0, 0
  local by_name = {}
  local acid_steam_plants = 0
  local fusion_reactors = 0
  local lightning_collectors = 0
  for _, e in pairs(surf.find_entities_filtered { force = force }) do
    local ty = e.type
    if ty == "fusion-reactor" then fusion_reactors = fusion_reactors + 1 end
    if ty == "lightning-attractor" then lightning_collectors = lightning_collectors + 1 end
    if ty == "assembling-machine" then
      local okr, rec = pcall(function() return e.get_recipe() end)
      if okr and rec and (rec.name == "acid-neutralisation" or rec.name == "acid-neutralization") then
        acid_steam_plants = acid_steam_plants + 1
      end
    end
    if BUDGET_GEN[ty] then
      local pr = e.prototype
      local w = proto_num(pr, "get_max_power_output", "max_power_output", e.quality) * 60
      local g = gen[e.name] or { n = 0, w = 0 }
      g.n = g.n + 1; g.w = g.w + w
      gen[e.name] = g
    elseif BUDGET_USE[ty] and e.electric_network_id then
      local pr = e.prototype
      local w = proto_num(pr, "get_max_energy_usage", "max_energy_usage", e.quality) * 60
      -- 原型满载耗电不含插件：装了插件的按耗电加成换算（实测加成已截断到 ≥ -80%）
      local cb = util.try_get(e, "consumption_bonus")
      if cb and cb ~= 0 then w = w * (1 + cb) end
      if w > 0 then
        use_w = use_w + w; n_use = n_use + 1
        by_name[e.name] = (by_name[e.name] or 0) + w
      end
    end
  end
  local boilers = #surf.find_entities_filtered { name = "boiler", force = force }
  local heat_exchangers = #surf.find_entities_filtered { name = "heat-exchanger", force = force }
  local reactors, reactor_w, heating_towers = 0, 0, 0
  for _, r in pairs(surf.find_entities_filtered { type = "reactor", force = force }) do
    if r.name == "heating-tower" then
      heating_towers = heating_towers + 1
    else
      reactors = reactors + 1
    end
    local base_w = proto_num(r.prototype, "get_max_energy_usage", "max_energy_usage", r.quality) * 60
    reactor_w = reactor_w + base_w * (1 + (util.try_get(r, "neighbour_bonus") or 0))
  end
  local solar_mult = 1.0
  local oks, sp = pcall(function() return surf.get_property("solar-power") end)
  if oks and type(sp) == "number" then solar_mult = sp / 100.0 end
  local okm, sm = pcall(function() return surf.solar_power_multiplier end)
  if okm and type(sm) == "number" and sm > 0 then solar_mult = solar_mult * sm end
  -- 太阳能按峰值算会虚高：指挥官按板数、蓄电池数和表面日照倍率算全天能恒定供的功率
  local accumulators = #surf.find_entities_filtered { type = "accumulator", force = force }
  return { generators = gen, boilers = boilers, heat_exchangers = heat_exchangers, reactors = reactors,
    reactor_w = reactor_w, heating_towers = heating_towers, acid_steam_plants = acid_steam_plants,
    fusion_reactors = fusion_reactors, lightning_collectors = lightning_collectors,
    surface_solar_mult = util.round(solar_mult, 4),
    accumulators = accumulators, use_w = use_w, consumers = n_use,
    by_name = by_name }
end

--- 电网拓扑（只读）：每张电网的电线杆坐标、可用发电机数、缺电用电机器数。
--- 给 Python 判断“哪张网有机器却没电、离哪张有电源的网最近”，再拉杆接通（2026-11-27 实机：两网相隔 20 格、工厂 10 小时全黑）。
--- 蒸汽机没负载时发电量为 0，所以电源按“有蒸汽的蒸汽机 / 太阳能等”计数，不看当前发电量。
local GEN_TYPES = { "generator", "solar-panel", "burner-generator", "electric-energy-interface", "fusion-generator", "lightning-attractor" }
local USE_TYPES = { "assembling-machine", "furnace", "lab", "inserter", "mining-drill", "radar", "roboport", "beacon",
  "pump", "electric-turret", "rocket-silo", "agricultural-tower" }
function S.pole_networks(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local nets, order = {}, {}
  local function net_of(nid)
    local netrec = nets[nid]
    if not netrec then
      netrec = { id = nid, poles = {}, gen_ready = 0, gen_total = 0, starved = 0, consumers = 0 }
      nets[nid] = netrec
      order[#order + 1] = nid
    end
    return netrec
  end
  for _, pole in pairs(surf.find_entities_filtered { force = force, type = "electric-pole" }) do
    local nid = pole.electric_network_id
    if nid then
      local plist = net_of(nid).poles
      plist[#plist + 1] = { util.round(pole.position.x, 1), util.round(pole.position.y, 1) }
    end
  end
  for _, g in pairs(surf.find_entities_filtered { force = force, type = GEN_TYPES }) do
    local nid = g.electric_network_id
    if nid then
      local gnet = net_of(nid)
      gnet.gen_total = gnet.gen_total + 1
      local ready = true
      if g.type == "generator" then
        local ok, fl = pcall(function() return g.get_fluid(1) end)
        ready = ok and fl ~= nil and (fl.amount or 0) > 0
      end
      if ready then gnet.gen_ready = gnet.gen_ready + 1 end
    end
  end
  local st = defines.entity_status
  for _, e in pairs(surf.find_entities_filtered { force = force, type = USE_TYPES }) do
    local nid = e.electric_network_id
    if nid then
      local unet = net_of(nid)
      unet.consumers = unet.consumers + 1
      local est = e.status
      if est == st.no_power or est == st.low_power then unet.starved = unet.starved + 1 end
    end
  end
  local out = {}
  for _, nid in ipairs(order) do out[#out + 1] = nets[nid] end
  return { networks = out }
end

--- 发电/用电功率（瓦）：取每个电网一根电线杆的统计，五秒精度的最近一个样本。
function S.power_flow(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local seen = {}
  local out = {}
  for _, pole in pairs(surf.find_entities_filtered { force = force, type = "electric-pole" }) do
    local nid = pole.electric_network_id
    if nid and not seen[nid] then
      seen[nid] = true
      local stats = pole.electric_network_statistics
      local prod, cons = 0, 0
      local precision = defines.flow_precision_index.five_seconds
      for name, _ in pairs(stats.output_counts) do
        prod = prod + util.flow_count(stats, name, "output", precision)
      end
      for name, _ in pairs(stats.input_counts) do
        cons = cons + util.flow_count(stats, name, "input", precision)
      end
      -- get_flow_count 对电网返回每 tick 焦耳的平均值，乘 60 得瓦
      out[#out + 1] = { id = nid, production_w = prod * 60, consumption_w = cons * 60 }
    end
  end
  local res = { networks = out }
  -- at = {x, y}：那根杆子在哪张电网上、这张网有没有发过电（有发电机接着；刚建、没接电站的总线电网是 false）
  if args.at then
    local p = surf.find_entities_filtered { position = util.pos(args.at), radius = 1.5, force = force,
      type = "electric-pole", limit = 1 }[1]
    if p then
      local produced = false
      for _, n in pairs(p.electric_network_statistics.output_counts) do
        if n and n > 0 then produced = true; break end
      end
      res.at = { id = p.electric_network_id, produced = produced }
    else
      res.at = { missing = true }
    end
  end
  return res
end

---------------------------------------------------------------------------
-- 产量统计：每分钟产出/消耗
---------------------------------------------------------------------------

function S.production(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local stats = force.get_item_production_statistics(surf)
  local fstats = nil
  pcall(function() fstats = force.get_fluid_production_statistics(surf) end)
  local precision = defines.flow_precision_index[args.precision or "one_minute"] or defines.flow_precision_index.one_minute
  local out = {}
  for _, name in ipairs(args.items or {}) do
    local st = stats
    if prototypes.fluid[name] and fstats then st = fstats end
    out[name] = {
      made = util.round(util.flow_count(st, name, "input", precision), 1),
      used = util.round(util.flow_count(st, name, "output", precision), 1),
    }
  end
  return out
end

---------------------------------------------------------------------------
-- 总线饱和度：Python 给出每条轨道的若干采样位置
---------------------------------------------------------------------------

function S.belt_saturation(args)
  local surf = util.surface(args.surface)
  local out = {}
  for _, lane in ipairs(args.lanes or {}) do
    local items, cap, found = 0, 0, 0
    local by_item = {}
    for _, p in ipairs(lane.positions or {}) do
      local pos = util.pos(p)
      local e = surf.find_entities_filtered { position = pos, type = { "transport-belt", "underground-belt", "splitter" }, limit = 1 }[1]
      if e then
        found = found + 1
        for li = 1, 2 do
          local line = e.get_transport_line(li)
          local c = util.contents_to_map(line.get_contents())
          for name, n in pairs(c) do
            items = items + n
            by_item[name] = (by_item[name] or 0) + n
          end
          cap = cap + math.max(1, line.line_length) * 4
        end
      end
    end
    out[#out + 1] = {
      id = lane.id,
      sampled = found,
      saturation = cap > 0 and util.round(items / cap, 2) or 0,
      items = util.top_n(by_item, 3),
    }
  end
  return out
end

---------------------------------------------------------------------------
-- 科研
---------------------------------------------------------------------------

function S.research()
  local force = util.force()
  local cur = force.current_research
  local queue = {}
  for _, t in pairs(force.research_queue or {}) do queue[#queue + 1] = t.name end
  local researched = 0
  local available = {}
  for name, t in pairs(force.technologies) do
    if t.researched then
      researched = researched + 1
    elseif t.enabled then
      local ready = true
      for _, pre in pairs(t.prerequisites) do
        if not pre.researched then ready = false; break end
      end
      if ready then available[#available + 1] = name end
    end
  end
  table.sort(available)
  return {
    current = cur and cur.name or nil,
    progress = cur and util.round(force.research_progress, 3) or nil,
    queue = queue,
    researched = researched,
    available = available,
  }
end

---------------------------------------------------------------------------
-- 原型导出（供 Python 求解器用真实数据，兼容 MachineSpeedMultiplier 等改速度的 Mod）
---------------------------------------------------------------------------

local function surface_conds_list(proto)
  local sc = util.try_get(proto, "surface_conditions")
  if type(sc) ~= "table" or #sc == 0 then return nil end
  local out = {}
  for _, c in ipairs(sc) do
    out[#out + 1] = { property = c.property, min = c.min, max = c.max }
  end
  return out
end

local function machine_sa_fields(p, rec)
  local er = util.try_get(p, "effect_receiver")
  if type(er) == "table" and type(er.base_effect) == "table" and er.base_effect.productivity and er.base_effect.productivity ~= 0 then
    rec.bp = er.base_effect.productivity
  end
  local sc = surface_conds_list(p)
  if sc then rec.sc = sc end
  local he = util.try_get(p, "heating_energy")
  if type(he) == "number" and he > 0 then rec.heat_w = he end
  local bp = util.try_get(p, "burner_prototype")
  if bp then
    rec.energy = "burner"
    local fcats = {}
    for fc, _ in pairs(util.try_get(bp, "fuel_categories") or {}) do fcats[#fcats + 1] = fc end
    table.sort(fcats)
    if #fcats > 0 then rec.fuel_cats = fcats end
  elseif util.try_get(p, "electric_energy_source_prototype") then
    rec.energy = "electric"
  end
  return rec
end

local function export_recipes(force, names)
  local out = {}
  local function one(r)
    local ing, prod, cat = {}, {}, nil
    for _, i in ipairs(r.ingredients) do ing[#ing + 1] = { i.type, i.name, i.amount } end
    for _, p in ipairs(r.products) do
      local amount = p.amount
      if amount == nil then amount = ((p.amount_min or 0) + (p.amount_max or 0)) / 2 end
      -- 2.1.24 实测：uranium-processing 等互斥概率配方用 shared_probability {min, max}，p.probability 为 nil
      local prob = p.probability
      if prob == nil then
        prob = p.independent_probability or 1
        if p.shared_probability then
          prob = prob * ((p.shared_probability.max or 1) - (p.shared_probability.min or 0))
        end
      end
      amount = amount * prob + (p.extra_count_fraction or 0)
      prod[#prod + 1] = { p.type, p.name, amount }
      local ig = p.ignored_by_productivity
      if type(ig) == "number" and ig > 0 then
        cat = cat or {}
        cat[p.name] = (cat[p.name] or 0) + ig
      end
    end
    local fr = force.recipes[r.name]
    local ae = util.try_get(r, "allowed_effects")
    local mp = util.try_get(r, "maximum_productivity")
    local pb = fr and util.try_get(fr, "productivity_bonus") or nil
    out[r.name] = {
      t = r.energy,
      i = ing,
      p = prod,
      c = util.recipe_categories(r),
      e = fr and fr.enabled or false,
      np = (ae and ae.productivity == false) or nil,
      sc = surface_conds_list(r),
      cat = cat,
      max_prod = (type(mp) == "number" and mp < 1000) and mp or nil,
      pb = (type(pb) == "number" and pb ~= 0) and pb or nil,
    }
  end
  if names then
    for _, n in ipairs(names) do
      local r = prototypes.recipe[n]
      if r then one(r) end
    end
  else
    for _, r in pairs(prototypes.recipe) do
      if not r.hidden and not r.parameter then one(r) end
    end
  end
  return out
end

local function proto_size(p)
  return { p.tile_width, p.tile_height }
end

--- 插件槽数和允许的效果（品质不管）
local function module_info(p, out)
  local n = util.try_get(p, "module_inventory_size")
  out.slots = n or 0
  local ae = util.try_get(p, "allowed_effects")
  if ae then
    local list = {}
    for _, k in ipairs({ "speed", "productivity", "consumption", "pollution" }) do
      if ae[k] then list[#list + 1] = k end
    end
    out.allowed = list
  end
  return out
end

local function export_modules(force)
  local out = {}
  for name, it in pairs(prototypes.item) do
    if it.type == "module" and not it.hidden then
      local fr = force.recipes[name]
      local eff = {}
      for k, v in pairs(it.module_effects or {}) do eff[k] = v end
      out[name] = { cat = it.category, tier = it.tier, eff = eff, e = fr and fr.enabled or false }
    end
  end
  return out
end

local function export_machines()
  local out = {}
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "crafting-machine" } }) do
    if not p.hidden then
      local cats = {}
      for c, _ in pairs(p.crafting_categories or {}) do cats[#cats + 1] = c end
      table.sort(cats)
      local rec = module_info(p, { type = p.type, speed = util.crafting_speed(p), cats = cats, size = proto_size(p), w = p.energy_usage and p.energy_usage * 60 or 0 })
      if p.type == "rocket-silo" and p.rocket_parts_required then rec.rpr = p.rocket_parts_required end
      machine_sa_fields(p, rec)
      out[p.name] = rec
    end
  end
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "type", type = "mining-drill" } }) do
    if not p.hidden then
      local cats = {}
      for c, _ in pairs(p.resource_categories or {}) do cats[#cats + 1] = c end
      table.sort(cats)
      local rec = module_info(p, {
        type = p.type, speed = p.mining_speed, cats = cats, res_cats = cats,
        size = proto_size(p), radius = p.get_mining_drill_radius(),
        w = p.energy_usage and p.energy_usage * 60 or 0,
      })
      local dr = util.try_get(p, "resource_drain_rate_percent")
      if type(dr) == "number" then rec.drain = dr / 100.0 end
      machine_sa_fields(p, rec)
      out[p.name] = rec
    end
  end
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "type", type = "lab" } }) do
    if not p.hidden then
      local rec = module_info(p, {
        type = p.type, speed = p.get_researching_speed(), size = proto_size(p),
        w = p.energy_usage and p.energy_usage * 60 or 0,
      })
      local dr = util.try_get(p, "science_pack_drain_rate_percent")
      if type(dr) == "number" then rec.drain = dr / 100.0 end
      local li = util.try_get(p, "lab_inputs")
      if type(li) == "table" and #li > 0 then rec.lab_inputs = li end
      machine_sa_fields(p, rec)
      out[p.name] = rec
    end
  end
  local oka, ags = pcall(function() return prototypes.get_entity_filtered { { filter = "type", type = "agricultural-tower" } } end)
  if oka and ags then
    for _, p in pairs(ags) do
      if not p.hidden then
        local rec = {
          type = p.type, speed = 1, size = proto_size(p),
          w = p.energy_usage and p.energy_usage * 60 or 0,
          radius = util.try_get(p, "agricultural_tower_radius"),
        }
        machine_sa_fields(p, rec)
        out[p.name] = rec
      end
    end
  end
  return out
end

local function export_logistics()
  local belts, ugs, inserters, poles = {}, {}, {}, {}
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "type", type = "transport-belt" } }) do
    if not p.hidden then belts[p.name] = { speed = p.belt_speed, items_per_s = util.round(p.belt_speed * 480, 2) } end
  end
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "type", type = "underground-belt" } }) do
    if not p.hidden then ugs[p.name] = { max = p.max_underground_distance } end
  end
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "type", type = "inserter" } }) do
    if not p.hidden then
      local rec = {
        rot = p.get_inserter_rotation_speed(),
        ext = util.try_get(p, "inserter_extension_speed"),
        electric = util.try_get(p, "electric_energy_source_prototype") ~= nil,
      }
      local sb = util.try_get(p, "belt_stack_size_bonus")
      if type(sb) == "number" and sb > 0 then rec.stack_bonus = sb end
      local fc = util.try_get(p, "filter_count")
      if type(fc) == "number" and fc > 0 then rec.filters = fc end
      local he = util.try_get(p, "heating_energy")
      if type(he) == "number" and he > 0 then rec.heat_w = he end
      inserters[p.name] = rec
    end
  end
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "type", type = "electric-pole" } }) do
    if not p.hidden then poles[p.name] = { supply = p.get_supply_area_distance(), wire = p.get_max_wire_distance(), size = proto_size(p) } end
  end
  return { belts = belts, undergrounds = ugs, inserters = inserters, poles = poles }
end

local function export_sa_entities()
  local out = {}
  local types = {
    "ammo-turret", "electric-turret", "fluid-turret", "artillery-turret",
    "lightning-attractor", "fusion-reactor", "fusion-generator", "reactor",
    "agricultural-tower", "rail-ramp", "rail-support",
  }
  for _, ty in ipairs(types) do
    local ok, list = pcall(function() return prototypes.get_entity_filtered { { filter = "type", type = ty } } end)
    if ok and list then
      for _, p in pairs(list) do
        if not p.hidden then
          local rec = {
            type = p.type,
            size = proto_size(p),
            electric = util.try_get(p, "electric_energy_source_prototype") ~= nil,
            sc = surface_conds_list(p),
          }
          local w = util.try_get(p, "energy_usage")
          if type(w) == "number" and w > 0 then rec.w = w * 60 end
          local he = util.try_get(p, "heating_energy")
          if type(he) == "number" and he > 0 then rec.heat_w = he end
          local ap = util.try_get(p, "attack_parameters")
          if type(ap) == "table" then
            rec.range = ap.range
            rec.min_range = ap.min_range
            if type(ap.ammo_categories) == "table" then
              local ac = {}
              for _, c in pairs(ap.ammo_categories) do
                local cn = (type(c) == "string" and c)
                  or ((type(c) == "table" or type(c) == "userdata") and util.try_get(c, "name"))
                  or nil
                if type(cn) == "string" then ac[#ac + 1] = cn end
              end
              table.sort(ac)
              if #ac > 0 then rec.ammo_cats = ac end
            end
          end
          local okr, lrange = pcall(function() return p.get_attraction_range_elongation() end)
          if not (okr and type(lrange) == "number" and lrange > 0) then
            okr, lrange = pcall(function() return p.lightning_protection_range end)
          end
          if not (okr and type(lrange) == "number" and lrange > 0) then
            okr, lrange = pcall(function() return p.range_elongation end)
          end
          if okr and type(lrange) == "number" and lrange > 0 then rec.range = lrange end
          out[p.name] = rec
        end
      end
    end
  end
  return out
end

local function surface_snapshot(surf)
  local props = {}
  local planet_name = nil
  local okp, planet = pcall(function() return surf.planet end)
  if okp and planet and planet.prototype then
    planet_name = planet.name
    local oksp, sp = pcall(function() return planet.prototype.surface_properties end)
    if oksp and type(sp) == "table" then
      for k, v in pairs(sp) do props[k] = v end
    end
  end
  for _, k in ipairs({ "gravity", "pressure", "magnetic-field", "solar-power" }) do
    if props[k] == nil then
      local okv, v = pcall(function() return surf.get_property(k) end)
      if okv and type(v) == "number" then props[k] = v end
    end
  end
  local okpol, pol = pcall(function() return surf.pollutant_type and surf.pollutant_type.name end)
  local okdt, dt = pcall(function() return surf.ticks_per_day end)
  return {
    name = surf.name,
    planet = planet_name,
    gravity = props["gravity"] or 10,
    pressure = props["pressure"] or 1000,
    magnetic_field = props["magnetic-field"] or 90,
    solar_power = props["solar-power"] or 100,
    pollutant = okpol and pol or nil,
    daytime_ticks = okdt and dt or nil,
    properties = props,
  }
end

local function export_surfaces()
  local out = {}
  for _, surf in pairs(game.surfaces) do
    out[surf.name] = surface_snapshot(surf)
  end
  return out
end

function S.list_surfaces()
  local out = {}
  for _, surf in pairs(game.surfaces) do
    local rec = surface_snapshot(surf)
    rec.index = surf.index
    rec.is_platform = surf.platform ~= nil
    out[#out + 1] = rec
  end
  table.sort(out, function(a, b) return a.index < b.index end)
  return { surfaces = out }
end

local function export_items()
  local out = {}
  for name, it in pairs(prototypes.item) do
    if not it.hidden then
      local okst, st = pcall(function() return it.get_spoil_ticks() end)
      if not (okst and type(st) == "number") then st = util.try_get(it, "spoil_ticks") end
      local sr = util.try_get(it, "spoil_result")
      local fv = util.try_get(it, "fuel_value")
      local fc = util.try_get(it, "fuel_category")
      local wt = util.try_get(it, "weight")
      if (type(st) == "number" and st > 0) or (type(fv) == "number" and fv > 0) or (type(wt) == "number" and wt > 0) then
        out[name] = {
          spoil_ticks = (type(st) == "number" and st > 0) and st or 0,
          spoil_result = (sr and sr.name) or nil,
          fuel_category = fc,
          fuel_value_j = (type(fv) == "number" and fv > 0) and fv or 0,
          rocket_lift_weight = (type(wt) == "number" and wt > 0) and wt or nil,
          stack_size = it.stack_size,
        }
      end
    end
  end
  return out
end

local function export_tiles()
  local fill_by_tile = {}
  for _, it in pairs(prototypes.item) do
    local pr = util.try_get(it, "place_as_tile_result")
    if pr and type(pr.tile_condition) == "table" then
      for _, tc in pairs(pr.tile_condition) do
        local tname = (type(tc) == "string") and tc or ((type(tc) == "table" or type(tc) == "userdata") and tc.name) or nil
        if tname then
          if fill_by_tile[tname] == nil or it.name == "landfill" or it.name == "ice-platform" then
            fill_by_tile[tname] = it.name
          end
        end
      end
    end
  end
  local out = {}
  for name, tl in pairs(prototypes.tile) do
    if not tl.hidden then
      local layers = tile_layers(tl)
      local llist = {}
      for lk, _ in pairs(layers) do llist[#llist + 1] = lk end
      table.sort(llist)
      local fl = tile_fluid_name(tl)
      local fill = fill_by_tile[name]
      local overlay = layers.meltable and "concrete" or nil
      if fl == "ammoniacal-solution" or name == "ammoniacal-ocean" or name == "ammoniacal-ocean-2" or name == "brash-ice" then
        overlay = "concrete"
      end
      if fl or fill or layers["meltable"] or layers["water_tile"] or layers["lava_tile"] then
        out[name] = {
          fluid = fl,
          collision_layers = llist,
          fill_item = fill,
          overlay_item = overlay,
          supports_rail_support = tile_supports_rail_support(name, layers, fl),
        }
      end
    end
  end
  return out
end

local function export_resources()
  local out = {}
  for _, p in pairs(prototypes.get_entity_filtered { { filter = "type", type = "resource" } }) do
    local mp = p.mineable_properties
    local prods = {}
    for _, pr in ipairs(mp.products or {}) do prods[#prods + 1] = { pr.type, pr.name, pr.amount or 1 } end
    out[p.name] = { time = mp.mining_time, category = p.resource_category, products = prods, fluid = mp.required_fluid,
      fluid_amount = mp.fluid_amount, infinite = p.infinite_resource }
  end
  return out
end

-- 科技树：是否已研究、前置、解锁的配方、研究成本（每单位科技包与秒数）、触发式科技的触发类型
local function export_technologies(force, names)
  local out = {}
  local function one(t)
    local proto = t.prototype
    local pre = {}
    for n, _ in pairs(t.prerequisites) do pre[#pre + 1] = n end
    table.sort(pre)
    local unlocks = {}
    for _, eff in ipairs(proto.effects or {}) do
      if eff.type == "unlock-recipe" and eff.recipe then unlocks[#unlocks + 1] = eff.recipe end
    end
    local ing = {}
    for _, i in ipairs(t.research_unit_ingredients or {}) do ing[#ing + 1] = { i.name, i.amount } end
    local trig = util.try_get(proto, "research_trigger")
    local trig_item = trig and trig.item
    local trig_item_name = (type(trig_item) == "table") and trig_item.name or (type(trig_item) == "string" and trig_item or nil)
    local count = 0
    if #ing > 0 then
      local ok, c = pcall(function() return t.research_unit_count end)
      count = ok and c or 0
    end
    out[t.name] = {
      r = t.researched,
      p = pre,
      u = unlocks,
      n = count,
      i = ing,
      s = util.round((t.research_unit_energy or 0) / 60, 3),
      tr = trig and trig.type or nil,
      ti = trig_item_name,
      tc = trig and trig.count or nil,
      lv = t.level,
    }
  end
  if names then
    for _, n in ipairs(names) do
      local t = force.technologies[n]
      if t then one(t) end
    end
  else
    for _, t in pairs(force.technologies) do
      if t.enabled then one(t) end
    end
  end
  return out
end

function S.export_prototypes(args)
  local force = util.force()
  local kind = args.kind or "recipes"
  if kind == "recipes" then return export_recipes(force, args.names) end
  if kind == "technologies" then return export_technologies(force, args.names) end
  if kind == "machines" then return export_machines() end
  if kind == "logistics" then return export_logistics() end
  if kind == "resources" then return export_resources() end
  if kind == "modules" then return export_modules(force) end
  if kind == "sa_entities" then return export_sa_entities() end
  if kind == "surfaces" then return export_surfaces() end
  if kind == "items" then return export_items() end
  if kind == "tiles" then return export_tiles() end
  if kind == "bonuses" then
    return {
      mining_productivity = force.mining_drill_productivity_bonus,
      laboratory_speed = force.laboratory_speed_modifier,
      inserter_stack = force.inserter_stack_size_bonus,
      manual_mining = force.manual_mining_speed_modifier,
    }
  end
  error("未知的原型类别 " .. tostring(kind))
end

---------------------------------------------------------------------------
-- 存量工厂感知 1：现有产能审计
---------------------------------------------------------------------------

local AUDIT_TYPES = { "assembling-machine", "furnace", "mining-drill", "rocket-silo" }

---------------------------------------------------------------------------
-- 插件补装目标：AI 登记过、有插件槽的机器，带当前插件和状态（Python 多次采样判断缺料/堵料）
---------------------------------------------------------------------------

local MODULE_TARGET_TYPES = { "assembling-machine", "furnace", "mining-drill", "lab" }

local function ai_built(e)
  local un = e.unit_number
  return un and storage.ai_built and storage.ai_built[un] ~= nil
end

--- 解析熔炉 previous_recipe（Factorio 2.0/2.1 中 pr.name 为 LuaRecipePrototype userdata，不可直接索引 prototypes.recipe）
local function resolve_recipe_proto(pr)
  if not pr then return nil end
  local rn = (type(pr) == "table") and pr.name or pr
  if type(rn) == "userdata" then return rn end
  if type(rn) == "string" then return prototypes.recipe[rn] end
  if type(rn) == "table" and type(rn.name) == "string" then return prototypes.recipe[rn.name] or rn end
  return nil
end

function S.module_targets(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local st = defines.entity_status
  local function status_name(s)
    if s == st.working or s == st.normal then return "working" end
    if s == st.no_ingredients or s == st.item_ingredient_shortage or s == st.fluid_ingredient_shortage
      or s == st.missing_science_packs then
      return "starved"
    end
    if s == st.full_output or s == st.not_enough_space_in_output or s == st.waiting_for_space_in_destination then return "blocked" end
    if s == st.low_power or s == st.no_power then return "power" end
    if s == st.no_minable_resources then return "depleted" end
    return "other"
  end
  local out = {}
  local filter = { force = force, type = MODULE_TARGET_TYPES }
  if args.area then filter.area = util.area(args.area) end
  for _, e in pairs(surf.find_entities_filtered(filter)) do
    local inv = e.get_module_inventory()
    if inv and #inv > 0 and ai_built(e) then
      local mods = {}
      for i = 1, #inv do
        local stk = inv[i]
        mods[i] = stk.valid_for_read and stk.name or ""
      end
      local key, recipe
      if e.type == "mining-drill" then
        local t = e.mining_target
        key = "mine:" .. ((t and t.valid) and t.name or "?")
      elseif e.type == "lab" then
        key = "lab:" .. e.name
      else
        local r = e.get_recipe()
        if not r and e.type == "furnace" and e.previous_recipe then
          r = resolve_recipe_proto(e.previous_recipe)
        end
        recipe = r and r.name or nil
        key = recipe or "?"
      end
      local w = 0
      local ok, v = pcall(function() return e.prototype.get_max_energy_usage(e.quality) end)
      if ok and v then w = v * 60 end
      out[#out + 1] = { n = e.name, x = e.position.x, y = e.position.y, t = e.type, k = key, r = recipe,
                        mo = mods, s = status_name(e.status), w = w }
    end
  end
  return { targets = out, tick = game.tick, mining_productivity = force.mining_drill_productivity_bonus }
end

--- 总线车道实测余量用（server/lane_audit.py）：给几个外框（AI 产线模块），返回每个框里每种固体产物的
--- 产能（件/秒，含速度/产能加成）和按状态分的产能：w 满速干活、b 出料堵、s 缺料、o 其他（缺电、没配方等）。
--- 出料堵的那部分产能就是下游没要走的，也就是这条车道上真正还能分出去的量。
function S.machine_flow(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local st = defines.entity_status
  local function cls(s)
    if s == st.working or s == st.normal then return "w" end
    if s == st.full_output or s == st.not_enough_space_in_output then return "b" end
    if s == st.no_ingredients or s == st.item_ingredient_shortage or s == st.fluid_ingredient_shortage then return "s" end
    return "o"
  end
  local out = {}
  for i, bx in ipairs(args.boxes or {}) do
    local items = {}
    local filter = { force = force, type = { "assembling-machine", "furnace" },
                     area = { { bx[1], bx[2] }, { bx[3], bx[4] } } }
    for _, e in pairs(surf.find_entities_filtered(filter)) do
      local r = e.get_recipe()
      if not r and e.type == "furnace" and e.previous_recipe then
        r = resolve_recipe_proto(e.previous_recipe)
      end
      if r then
        local crafts = e.crafting_speed / r.energy
        local k = cls(e.status)
        for _, p in ipairs(r.products) do
          if p.type == "item" then
            local amount = p.amount or ((p.amount_min or 0) + (p.amount_max or 0)) / 2
            local v = crafts * amount * (p.probability or 1) * (1 + e.productivity_bonus)
            local it = items[p.name]
            if not it then it = { cap = 0, w = 0, b = 0, s = 0, o = 0, n = 0 }; items[p.name] = it end
            it.cap = it.cap + v
            it[k] = it[k] + v
            it.n = it.n + 1
          end
        end
      end
    end
    out[i] = items
  end
  return { boxes = out, tick = game.tick }
end

function S.audit_existing_factory(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local filter = { force = force, type = AUDIT_TYPES }
  if args.area then
    filter.area = util.area(args.area)
  elseif args.center and args.radius then
    local c = util.pos(args.center)
    local r = tonumber(args.radius) or 128
    filter.area = util.area_around(c, r)
  end
  local st = defines.entity_status
  local recipes = {}   -- recipe -> { machines, ai, human, crafts_per_s, status = {} }
  local items = {}     -- item -> { prod, cons }
  local function flow(name, key, v)
    local it = items[name]
    if not it then it = { prod = 0, cons = 0 }; items[name] = it end
    it[key] = it[key] + v
  end
  local function status_name(s)
    if s == st.working then return "working" end
    if s == st.no_ingredients or s == st.item_ingredient_shortage or s == st.fluid_ingredient_shortage then return "starved" end
    if s == st.full_output or s == st.not_enough_space_in_output then return "blocked" end
    if s == st.low_power or s == st.no_power then return "power" end
    if s == st.no_minable_resources then return "depleted" end
    return "other"
  end
  local mining_bonus = force.mining_drill_productivity_bonus
  local count = 0
  for _, e in pairs(surf.find_entities_filtered(filter)) do
    count = count + 1
    local key, crafts, prod_bonus = nil, 0, 0
    if e.type == "mining-drill" then
      local target = e.mining_target
      if target and target.valid then
        local mp = target.prototype.mineable_properties
        key = "mine:" .. target.name
        local speed = e.prototype.mining_speed * (1 + e.speed_bonus)
        crafts = speed / mp.mining_time
        prod_bonus = e.productivity_bonus + mining_bonus
        for _, pr in ipairs(mp.products or {}) do
          flow(pr.name, "prod", crafts * (pr.amount or 1) * (1 + prod_bonus))
        end
        if mp.required_fluid then flow(mp.required_fluid, "cons", crafts * (mp.fluid_amount or 0) / 10) end
      end
    else
      local r = e.get_recipe()
      if not r and e.type == "furnace" then
        r = resolve_recipe_proto(e.previous_recipe)
      end
      if r then
        key = r.name
        crafts = e.crafting_speed / r.energy
        prod_bonus = e.productivity_bonus
        for _, p in ipairs(r.products) do
          local amount = p.amount or ((p.amount_min or 0) + (p.amount_max or 0)) / 2
          flow(p.name, "prod", crafts * amount * (p.probability or 1) * (1 + prod_bonus))
        end
        for _, i in ipairs(r.ingredients) do flow(i.name, "cons", crafts * i.amount) end
      end
    end
    if key then
      local rec = recipes[key]
      if not rec then rec = { machines = 0, ai = 0, crafts_per_s = 0, status = {} }; recipes[key] = rec end
      rec.machines = rec.machines + 1
      if S.is_ai_built(e) then rec.ai = rec.ai + 1 end
      rec.crafts_per_s = rec.crafts_per_s + crafts
      local sn = status_name(e.status)
      rec.status[sn] = (rec.status[sn] or 0) + 1
    end
  end
  -- 余量表：理论产出 - 理论消耗（每秒）
  local balance = {}
  for name, it in pairs(items) do
    balance[name] = { prod = util.round(it.prod, 2), cons = util.round(it.cons, 2), net = util.round(it.prod - it.cons, 2) }
  end
  for _, rec in pairs(recipes) do rec.crafts_per_s = util.round(rec.crafts_per_s, 3) end
  return { machines = count, recipes = recipes, balance = balance }
end

---------------------------------------------------------------------------
-- 存量工厂感知 2：取料点发现（传送带、箱子、储液罐、物流网，加上人类标注的 TAP 标签）
---------------------------------------------------------------------------

function S.find_supply_points(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local center = util.pos(args.center or { 0, 0 })
  local radius = clamp_radius(args.radius, 160)
  local want = args.item
  local area = util.area_around(center, radius)
  local cell = 8
  local clusters = {} -- item|kind|cell -> cluster

  local function add(item, kind, pos, amount, cap, ai)
    if want and item ~= want then return end
    local k = item .. "|" .. kind .. "|" .. math.floor(pos.x / cell) .. ":" .. math.floor(pos.y / cell)
    local c = clusters[k]
    local d2 = util.dist2(pos, center)
    if not c then
      c = { item = item, kind = kind, n = 0, amount = 0, cap = 0, best = pos, best_d2 = d2, ai = 0 }
      clusters[k] = c
    end
    c.n = c.n + 1
    c.amount = c.amount + amount
    c.cap = c.cap + cap
    if ai then c.ai = c.ai + 1 end
    if d2 < c.best_d2 then c.best_d2 = d2; c.best = pos end
  end

  for _, e in pairs(surf.find_entities_filtered { area = area, force = force, type = { "transport-belt", "underground-belt", "splitter" } }) do
    local ai = S.is_ai_built(e)
    for li = 1, 2 do
      local line = e.get_transport_line(li)
      local cap = math.max(1, line.line_length) * 4
      for name, n in pairs(util.contents_to_map(line.get_contents())) do
        add(name, "belt", e.position, n, cap, ai)
      end
    end
  end
  for _, e in pairs(surf.find_entities_filtered { area = area, force = force, type = { "container", "logistic-container" } }) do
    local inv = e.get_inventory(defines.inventory.chest)
    if inv then
      for name, n in pairs(util.contents_to_map(inv.get_contents())) do
        add(name, e.type == "logistic-container" and "logistic_chest" or "chest", e.position, n, 0, S.is_ai_built(e))
      end
    end
  end
  for _, e in pairs(surf.find_entities_filtered { area = area, force = force, type = "storage-tank" }) do
    for name, n in pairs(e.get_fluid_contents()) do
      add(name, "tank", e.position, n, e.prototype.fluid_capacity, S.is_ai_built(e))
    end
  end

  local out = {}
  for _, c in pairs(clusters) do
    local sat = nil
    if c.kind == "belt" and c.cap > 0 then sat = util.round(c.amount / c.cap, 2) end
    if c.kind == "tank" and c.cap > 0 then sat = util.round(c.amount / c.cap, 2) end
    out[#out + 1] = {
      item = c.item, kind = c.kind,
      pos = { x = c.best.x, y = c.best.y },
      dist = util.round(math.sqrt(c.best_d2), 1),
      entities = c.n, amount = math.floor(c.amount), saturation = sat,
      ai_built = c.ai > 0 and c.ai or nil,
    }
  end
  table.sort(out, function(a, b) return a.dist < b.dist end)
  local limit = tonumber(args.limit) or 12
  local res = {}
  for i = 1, math.min(limit, #out) do res[i] = out[i] end

  -- 物流网络库存
  local networks = {}
  local nets = force.logistic_networks[surf.name]
  if nets then
    for _, net in pairs(nets) do
      local n = want and net.get_item_count(want) or 0
      if (not want) or n > 0 then
        networks[#networks + 1] = { id = net.network_id, count = want and n or nil, robots = net.available_construction_robots }
      end
    end
  end
  -- 人类 TAP 标签优先
  local tags = S.read_map_tags(args)
  local taps = {}
  for _, t in ipairs(tags.taps) do
    if (not want) or t.item == want then taps[#taps + 1] = t end
  end
  return { points = res, total = #out, logistic_networks = networks, tagged_taps = taps }
end

---------------------------------------------------------------------------
-- 存量工厂感知 3：地图协作标签
--   [AI_ZONE]          以标签为中心的默认尺寸施工区
--   [AI_ZONE:WxH]      以标签为中心、宽 W 高 H 的施工区
--   [AI_ZONE:名字]     同名标签两个为一组，作为矩形对角
--   [NO_AI] / [NO_AI:WxH]   禁止 AI 施工区
--   [TAP:物品名]       人类指定的取料口
---------------------------------------------------------------------------

local function parse_size(s)
  local w, h = string.match(s or "", "^(%d+)[xX*](%d+)$")
  if w then return tonumber(w), tonumber(h) end
  return nil
end

function S.read_map_tags(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local default = storage.config.default_zone_size
  local zones, no_zones, taps, pairs_by_name, other = {}, {}, {}, {}, {}
  for _, tag in pairs(force.find_chart_tags(surf)) do
    local text = tag.text or ""
    local p = tag.position
    local user = tag.last_user and tag.last_user.name or nil
    local handled = false
    for kind, param in string.gmatch(text, "%[([%a_]+):?([^%]]*)%]") do
      local K = string.upper(kind)
      if K == "AI_ZONE" or K == "NO_AI" then
        handled = true
        local w, h = parse_size(param)
        if param ~= "" and not w and K == "AI_ZONE" then
          local list = pairs_by_name[param]
          if not list then list = {}; pairs_by_name[param] = list end
          list[#list + 1] = p
        else
          w = w or default
          h = h or default
          local box = { p.x - w / 2, p.y - h / 2, p.x + w / 2, p.y + h / 2 }
          local z = { box = box, center = { x = p.x, y = p.y }, by = user, text = text }
          if K == "AI_ZONE" then zones[#zones + 1] = z else no_zones[#no_zones + 1] = z end
        end
      elseif K == "TAP" then
        handled = true
        taps[#taps + 1] = { item = param, pos = { x = p.x, y = p.y }, by = user }
      end
    end
    if not handled and string.find(text, "AI", 1, true) then
      other[#other + 1] = { text = text, pos = { x = p.x, y = p.y }, by = user }
    end
  end
  for name, list in pairs(pairs_by_name) do
    if #list >= 2 then
      local a, b = list[1], list[2]
      zones[#zones + 1] = {
        box = { math.min(a.x, b.x), math.min(a.y, b.y), math.max(a.x, b.x), math.max(a.y, b.y) },
        center = { x = (a.x + b.x) / 2, y = (a.y + b.y) / 2 }, name = name,
      }
    else
      other[#other + 1] = { text = "[AI_ZONE:" .. name .. "] 只有一个角", pos = list[1] }
    end
  end
  return { zones = zones, no_ai = no_zones, taps = taps, unparsed = other }
end

--- 查询区域内友方实体的坐标与燃料/进料/出料/箱子库存（燃烧时代自举与开荒状态感知用）
function S.inspect_entities(args)
  args = args or {}
  local surf = util.surface(args.surface)
  local force = util.force()
  local filter = { force = force }
  if args.area then
    filter.area = util.area(args.area)
  else
    filter.position = util.pos(args.position or { 0, 0 })
    filter.radius = clamp_radius(args.radius, 96)
  end
  if args.names then filter.name = args.names end
  if args.types then filter.type = args.types end
  local limit = math.min(tonumber(args.limit) or 200, 500)
  local out = {}
  for _, e in pairs(surf.find_entities_filtered(filter)) do
    if #out >= limit then break end
    if e.type ~= "character" and e.type ~= "entity-ghost" and (not args.ai_only or ai_built(e)) then
      local rec = {
        name = e.name,
        type = e.type,
        x = util.round(e.position.x, 1),
        y = util.round(e.position.y, 1),
      }
      local finv = e.get_fuel_inventory()
      if finv and #finv > 0 then rec.fuel = util.contents_to_map(finv.get_contents()) end
      local iinv = e.get_inventory(defines.inventory.crafter_input)
        or e.get_inventory(defines.inventory.lab_input)
      if iinv and #iinv > 0 then rec.input = util.contents_to_map(iinv.get_contents()) end
      local oinv = e.get_inventory(defines.inventory.crafter_output)
      if oinv and #oinv > 0 then rec.output = util.contents_to_map(oinv.get_contents()) end
      local cinv = e.get_inventory(defines.inventory.chest)
      if cinv and #cinv > 0 then rec.chest = util.contents_to_map(cinv.get_contents()) end
      out[#out + 1] = rec
    end
  end
  return { entities = out, total = #out }
end

return S

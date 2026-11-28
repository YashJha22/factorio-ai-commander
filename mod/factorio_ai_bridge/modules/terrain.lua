-- 改地形（全星球 Space Age 适配）：
--   Nauvis   : landfill（水） + cliff-explosives（悬崖）
--   Vulcanus : foundation（岩浆） + cliff-explosives（火山悬崖）
--   Fulgora  : foundation（深/浅油海）
--   Gleba    : landfill（水/湿地） 或 artificial-*-soil / overgrowth-*-soil（农田湿地）
--   Aquilo   : ice-platform（氨海/碎冰） -> concrete / refined-concrete（覆盖 meltable 冰面，不可用 stone-brick）
--   Platform : space-platform-foundation（虚空）
-- 三种模式：instant / ghost / character。

local util = require("modules.util")
local A = require("modules.agent_controller")

local T = {}

local FILL = "landfill"
local CONCRETE = "concrete"

local function tile_layers(proto)
  if not proto then return {} end
  local ok, cm = pcall(function() return proto.collision_mask end)
  if ok and type(cm) == "table" and type(cm.layers) == "table" then return cm.layers end
  return {}
end

--- 返回该物品放置后的目标地块名；不可放在 (x, y) 时返回 nil。
local function tile_item_result(surf, x, y, item_name)
  local it = prototypes.item[item_name]
  local pr = it and it.place_as_tile_result
  if not pr or not pr.result then return nil end
  local res_name = (type(pr.result) == "string") and pr.result or pr.result.name
  local tile = surf.get_tile(x, y)
  if not tile.valid or tile.name == "out-of-map" or tile.name == res_name then return nil end
  -- 1) 白名单 tile_condition（landfill / foundation / ice-platform / artificial-*-soil / overgrowth-*-soil）
  local tc = pr.tile_condition
  if type(tc) == "table" and next(tc) ~= nil then
    for _, c in pairs(tc) do
      local cname = (type(c) == "string") and c or ((type(c) == "table" or type(c) == "userdata") and c.name) or nil
      if cname == tile.name then return res_name end
    end
    return nil
  end
  -- 2) 碰撞层条件 condition（concrete / refined-concrete / stone-brick / space-platform-foundation）
  local layers = tile_layers(tile.prototype)
  local cond = pr.condition and pr.condition.layers
  if type(cond) == "table" and next(cond) ~= nil then
    local hit = false
    for layer, _ in pairs(cond) do
      if layers[layer] then hit = true; break end
    end
    if pr.invert then
      if not hit then return nil end
    else
      if hit then return nil end
    end
  end
  return res_name
end

local function fill_ok(surf, x, y, item_name)
  return tile_item_result(surf, x, y, item_name or FILL) ~= nil
end

local function cliff_at(surf, p)
  return surf.find_entities_filtered { type = "cliff", position = p, radius = 0.6, limit = 1 }[1]
end

local function collect_hazard_tiles(surf, area)
  local seen, out = {}, {}
  local function add_list(list)
    for _, t in pairs(list or {}) do
      local p = t.position
      local k = p.x .. ":" .. p.y
      if t.name ~= "out-of-map" and not seen[k] then
        seen[k] = true
        out[#out + 1] = t
      end
    end
  end
  local okw, wt = pcall(function() return surf.find_tiles_filtered { area = area, collision_mask = "water_tile" } end)
  if okw then
    add_list(wt)
  else
    add_list(surf.find_tiles_filtered { area = area, name = { "water", "deepwater", "water-green", "deepwater-green", "water-shallow", "water-mud" } })
  end
  local okl, lt = pcall(function() return surf.find_tiles_filtered { area = area, collision_mask = "lava_tile" } end)
  if okl then add_list(lt) end
  local oke, et = pcall(function() return surf.find_tiles_filtered { area = area, collision_mask = "empty_space" } end)
  if oke then add_list(et) end
  return out
end

--- 框里能填的液/空地块、可融化冰面和悬崖：
--- { water = {{x,y}...}, meltable = {{x,y}...}, cliffs = {...}, ghosts = 地块虚影数, marked = 已标拆的悬崖数 }
function T.detail(args)
  local surf = util.surface(args.surface)
  local area = util.area(args.area)
  local x0, y0 = math.floor(area.left_top.x), math.floor(area.left_top.y)
  local x1, y1 = math.ceil(area.right_bottom.x), math.ceil(area.right_bottom.y)
  if (x1 - x0) * (y1 - y0) > 65536 then error("区域不能超过 65536 格") end
  local item = args.tile_item or FILL
  local water = {}
  if args.water ~= false then
    for _, t in ipairs(collect_hazard_tiles(surf, area)) do
      local p = t.position
      if fill_ok(surf, p.x, p.y, item) then water[#water + 1] = { p.x, p.y } end
    end
  end
  local meltable = {}
  if args.meltable ~= false then
    local okm, mt = pcall(function() return surf.find_tiles_filtered { area = area, collision_mask = "meltable" } end)
    if okm and mt then
      for _, t in pairs(mt) do
        local p = t.position
        if t.name ~= "out-of-map" then meltable[#meltable + 1] = { p.x, p.y } end
      end
    end
  end
  local cliffs, marked = {}, 0
  for _, c in pairs(surf.find_entities_filtered { area = area, type = "cliff" }) do
    local b = c.bounding_box
    cliffs[#cliffs + 1] = { x = c.position.x, y = c.position.y, box = { b.left_top.x, b.left_top.y, b.right_bottom.x, b.right_bottom.y } }
    if c.to_be_deconstructed() then marked = marked + 1 end
  end
  local ghosts = surf.count_entities_filtered { area = area, name = "tile-ghost" }
  return { water = water, meltable = meltable, tile_item = item, cliffs = cliffs, ghosts = ghosts, marked = marked }
end

--- 动手：
---   tiles         = {{x,y}...} 用 tile_item（默认 landfill，可传 foundation / ice-platform / artificial-*-soil 等）覆盖
---   overlay_tiles = {{x,y}...} 已有 meltable 冰面等直接用 overlay_item（默认 concrete）覆盖
---   overlay_item  = 可选二层覆盖（Aquilo：instant 模式下 tiles 铺完 ice-platform 后立刻再铺 concrete）
---   cliffs        = {{x,y}...} 要炸的悬崖
---   mode          = instant / ghost / character
function T.apply(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local mode = args.mode or "instant"
  local tile_item = args.tile_item or FILL
  local overlay_item = args.overlay_item
  local tiles, overlay, cliffs = {}, {}, {}
  local fill_res = nil
  for _, p in pairs(args.tiles or {}) do
    local x, y = math.floor(p[1] or p.x), math.floor(p[2] or p.y)
    local res = tile_item_result(surf, x, y, tile_item)
    if res then
      fill_res = res
      tiles[#tiles + 1] = { x = x, y = y }
    end
  end
  local ov_item = overlay_item or ((args.overlay_tiles and #args.overlay_tiles > 0) and CONCRETE or nil)
  local ov_res = nil
  if ov_item then
    for _, p in pairs(args.overlay_tiles or {}) do
      local x, y = math.floor(p[1] or p.x), math.floor(p[2] or p.y)
      local res = tile_item_result(surf, x, y, ov_item)
      if res then
        ov_res = res
        overlay[#overlay + 1] = { x = x, y = y }
      end
    end
  end
  for _, p in pairs(args.cliffs or {}) do
    local c = cliff_at(surf, util.pos(p))
    if c then cliffs[#cliffs + 1] = c end
  end
  local out = { mode = mode, tile_item = tile_item, tiles = #tiles, overlay = #overlay, cliffs = #cliffs }
  if mode == "instant" then
    if #tiles > 0 and fill_res then
      local set = {}
      for _, t in ipairs(tiles) do set[#set + 1] = { name = fill_res, position = t } end
      surf.set_tiles(set, true, true, true, true)
    end
    -- Aquilo 二阶段覆盖：刚铺完的 ice-platform 也直接盖上 concrete / refined-concrete
    if overlay_item then
      local set2 = {}
      for _, t in ipairs(tiles) do
        local r2 = tile_item_result(surf, t.x, t.y, overlay_item)
        if r2 then set2[#set2 + 1] = { name = r2, position = t } end
      end
      for _, t in ipairs(overlay) do
        local r2 = tile_item_result(surf, t.x, t.y, overlay_item)
        if r2 then set2[#set2 + 1] = { name = r2, position = t } end
      end
      if #set2 > 0 then surf.set_tiles(set2, true, true, true, true) end
      out.overlay_done = #set2
    elseif #overlay > 0 and ov_res then
      local set2 = {}
      for _, t in ipairs(overlay) do set2[#set2 + 1] = { name = ov_res, position = t } end
      surf.set_tiles(set2, true, true, true, true)
      out.overlay_done = #set2
    end
    local n = 0
    for _, c in ipairs(cliffs) do
      if c.valid then c.destroy { do_cliff_correction = true }; n = n + 1 end
    end
    out.destroyed = n
  elseif mode == "ghost" then
    local g = 0
    local function place_ghost(t, inner_name)
      local have = surf.find_entities_filtered { name = "tile-ghost", position = { t.x + 0.5, t.y + 0.5 }, radius = 0.4, limit = 1 }[1]
      if not have then
        local e = surf.create_entity { name = "tile-ghost", inner_name = inner_name, position = { t.x + 0.5, t.y + 0.5 }, force = force }
        if e then g = g + 1 end
      end
    end
    if fill_res then
      for _, t in ipairs(tiles) do place_ghost(t, fill_res) end
    end
    if ov_res then
      for _, t in ipairs(overlay) do place_ghost(t, ov_res) end
    end
    local m = 0
    for _, c in ipairs(cliffs) do
      if not c.to_be_deconstructed() and c.order_deconstruction(force) then m = m + 1 end
    end
    out.ghosts, out.marked = g, m
  elseif mode == "character" then
    local id = args.agent or "main"
    local tl, ov_tl, cl = {}, {}, {}
    for _, t in ipairs(tiles) do tl[#tl + 1] = { t.x, t.y } end
    for _, t in ipairs(overlay) do ov_tl[#ov_tl + 1] = { t.x, t.y } end
    for _, c in ipairs(cliffs) do cl[#cl + 1] = { c.position.x, c.position.y } end
    out.queued = A.enqueue_terraform(id, tl, cl, tile_item, ov_item, ov_tl, surf.name)
  else
    error("不认识的施工模式 " .. tostring(mode))
  end
  return out
end

return T

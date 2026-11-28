-- 防御：虫巢/敌情分布、AI 产线分布、全类型 AI 炮塔状态（机枪/激光/火焰/特斯拉/火箭/电磁炮/重炮）、
-- 多弹种分类补弹、以及太空时代行星灾害感知（火山星毁灭者领地、福尔戈拉避雷覆盖、阿奎罗冻伤与热管状态）。
-- 2.1.24 原型：机枪炮塔射程 18、2×2；重炮炮塔弹药在 artillery_turret_ammo；其余实弹炮塔在 turret_ammo。

local util = require("modules.util")
local Q = require("modules.event_queue")
local S = require("modules.scanner")
local A = require("modules.agent_controller")

local D = {}

local TURRET_TYPES = { "ammo-turret", "electric-turret", "fluid-turret", "artillery-turret" }
local DEFENSE_TYPES = {
  "ammo-turret", "electric-turret", "fluid-turret", "artillery-turret",
  "wall", "gate", "radar", "lightning-attractor",
}
-- 注意：radar 故意不放进 POLLUTERS（避免无产线纯雷达被当成受保护产线场地）
local POLLUTERS = {
  "mining-drill", "boiler", "furnace", "assembling-machine",
  "rocket-silo", "lab", "agricultural-tower",
}
local SITE_ALL_SKIP_TYPES = {
  ["transport-belt"] = true, ["underground-belt"] = true, ["splitter"] = true,
  ["pipe"] = true, ["pipe-to-ground"] = true,
  ["electric-pole"] = true, ["wall"] = true, ["gate"] = true,
  ["heat-pipe"] = true, ["lightning-attractor"] = true,
  ["straight-rail"] = true, ["curved-rail-a"] = true, ["curved-rail-b"] = true,
  ["half-diagonal-rail"] = true, ["elevated-straight-rail"] = true,
  ["elevated-curved-rail-a"] = true, ["elevated-curved-rail-b"] = true,
  ["elevated-half-diagonal-rail"] = true, ["rail-signal"] = true, ["rail-chain-signal"] = true,
  ["entity-ghost"] = true, ["tile-ghost"] = true, ["item-request-proxy"] = true,
  ["character"] = true, ["item-entity"] = true, ["corpse"] = true, ["character-corpse"] = true,
}
local HAZARD_SKIP_TYPES = {
  ["entity-ghost"] = true, ["tile-ghost"] = true, ["item-request-proxy"] = true,
  ["character"] = true, ["item-entity"] = true, ["corpse"] = true, ["character-corpse"] = true,
  ["deconstructible-tile-proxy"] = true, ["highlight-box"] = true, ["flying-text"] = true,
}
local AMMO_RANK = {
  ["firearm-magazine"] = 1,
  ["piercing-rounds-magazine"] = 2,
  ["uranium-rounds-magazine"] = 3,
  ["rocket"] = 1,
  ["explosive-rocket"] = 2,
  ["railgun-ammo"] = 1,
  ["artillery-shell"] = 1,
}
local AMMO_CAT_FALLBACK = {
  ["firearm-magazine"] = "bullet",
  ["piercing-rounds-magazine"] = "bullet",
  ["uranium-rounds-magazine"] = "bullet",
  ["rocket"] = "rocket",
  ["explosive-rocket"] = "rocket",
  ["railgun-ammo"] = "railgun",
  ["artillery-shell"] = "artillery-shell",
}
local TURRET_CAT_FALLBACK = {
  ["gun-turret"] = "bullet",
  ["rocket-turret"] = "rocket",
  ["railgun-turret"] = "railgun",
  ["artillery-turret"] = "artillery-shell",
}
local LIGHTNING_RANGE_FALLBACK = {
  ["lightning-rod"] = 15,
  ["lightning-collector"] = 25,
}
local DEMOLISHER_RADIUS_FALLBACK = {
  ["small-demolisher"] = 96,
  ["medium-demolisher"] = 128,
  ["big-demolisher"] = 160,
}

local function safe_filter(surf, flt)
  local ok, res = pcall(function() return surf.find_entities_filtered(flt) end)
  if ok and type(res) == "table" then return res end
  return {}
end

local function ammo_inv_id(e)
  if e.type == "artillery-turret" then
    return defines.inventory.artillery_turret_ammo
  end
  return defines.inventory.turret_ammo
end

local function ammo_of(e)
  local inv_id = ammo_inv_id(e)
  if not inv_id then return nil end
  local ok, inv = pcall(function() return e.get_inventory(inv_id) end)
  if not (ok and inv) then return nil end
  return inv.get_item_count()
end

local function item_ammo_category(item_name)
  local proto = prototypes.item[item_name]
  if proto then
    local ok, cat = pcall(function()
      if proto.ammo_category then
        return type(proto.ammo_category) == "string" and proto.ammo_category or proto.ammo_category.name
      end
      return nil
    end)
    if ok and cat then return cat end
  end
  return AMMO_CAT_FALLBACK[item_name]
end

local function turret_accepts_item(e, item_name)
  local icat = item_ammo_category(item_name)
  if not icat then return false end
  if e.type == "artillery-turret" then
    return icat == "artillery-shell"
  end
  local ok, cats = pcall(function()
    local ap = e.prototype.attack_parameters
    if not ap then return nil end
    if ap.ammo_categories then return ap.ammo_categories end
    if ap.ammo_category then return { ap.ammo_category } end
    return nil
  end)
  if ok and type(cats) == "table" then
    for _, c in pairs(cats) do
      local cname = type(c) == "string" and c or ((type(c) == "table" or type(c) == "userdata") and c.name) or nil
      if cname == icat then return true end
    end
    return false
  end
  local fb = TURRET_CAT_FALLBACK[e.name]
  if fb then return fb == icat end
  return icat == "bullet"
end

local function is_electric_connected(e)
  local ok, conn = pcall(function() return e.is_connected_to_electric_network() end)
  if ok then return conn end
  return nil
end

local function is_entity_frozen(e)
  local ok1, f1 = pcall(function() return e.frozen end)
  if ok1 and f1 ~= nil then return f1 == true end
  local ok2, f2 = pcall(function()
    return defines.entity_status and defines.entity_status.frozen and e.status == defines.entity_status.frozen
  end)
  return ok2 and f2 == true
end

local function attractor_range(e)
  local p = e.prototype
  local ok0, r0 = pcall(function() return p.get_attraction_range_elongation(e.quality) end)
  if ok0 and type(r0) == "number" and r0 > 0 then return r0 end
  local ok1, r1 = pcall(function() return p.lightning_protection_range end)
  if ok1 and type(r1) == "number" and r1 > 0 then return r1 end
  local ok2, r2 = pcall(function() return p.range_elongation end)
  if ok2 and type(r2) == "number" and r2 > 0 then return r2 end
  return LIGHTNING_RANGE_FALLBACK[e.name] or 15
end

--- Factorio 2.0/2.1 火山星毁灭者为表面级 LuaSegmentedUnit（非 LuaEntity），find_entities_filtered 查不到：
--- 优先通过 surf.get_segmented_units() 获取，其次回退 segment 实体（e.segmented_unit），最后兼容旧式 segmented-unit 过滤。
local function seg_unit_pos(u)
  local ok_n, nodes = pcall(function() return u.get_body_nodes and u.get_body_nodes() or nil end)
  if ok_n and type(nodes) == "table" and nodes[1] then
    local n1 = nodes[1]
    local nx, ny = n1.x or n1[1], n1.y or n1[2]
    if type(nx) == "number" and type(ny) == "number" then return { x = nx, y = ny } end
  end
  local ok_p, pos = pcall(function() return u.position end)
  if ok_p and pos and type(pos.x) == "number" and type(pos.y) == "number" then return pos end
  local ok_s, segs = pcall(function() return u.segments end)
  if ok_s and type(segs) == "table" and segs[1] and segs[1].valid then return segs[1].position end
  return nil
end

local function seg_unit_info(u, fallback_pos)
  if not (u and u.valid) then return nil end
  local pos = seg_unit_pos(u) or fallback_pos
  if not pos then return nil end
  local ok_pr, pr = pcall(function() return u.prototype end)
  local name = (ok_pr and pr and util.try_get(pr, "name")) or util.try_get(u, "name") or "demolisher"
  local hp, mhp = nil, nil
  pcall(function() hp = u.health end)
  pcall(function() mhp = u.max_health end)
  if not mhp and ok_pr and pr then pcall(function() mhp = pr.max_health end) end
  local terr = nil
  pcall(function() terr = u.territory end)
  local uid = util.try_get(u, "unit_number")
  return { name = name, pos = pos, hp = hp, max_hp = mhp, territory = terr, id = uid, raw = u }
end

local function collect_demolishers(surf, area)
  local out, seen = {}, {}
  local function in_area(p)
    if not area then return true end
    local lt = area.left_top or area[1]
    local rb = area.right_bottom or area[2]
    local x0, y0 = lt.x or lt[1], lt.y or lt[2]
    local x1, y1 = rb.x or rb[1], rb.y or rb[2]
    return p.x >= x0 and p.x <= x1 and p.y >= y0 and p.y <= y1
  end
  local function add_rec(rec)
    if not rec or not in_area(rec.pos) then return end
    local key = rec.id or rec.raw
    if key and seen[key] then return end
    if key then seen[key] = true end
    out[#out + 1] = rec
  end
  -- 1) 标准 2.0/2.1 API：surf.get_segmented_units()
  local ok_su, su_list = pcall(function() return surf.get_segmented_units and surf.get_segmented_units() or nil end)
  if ok_su and type(su_list) == "table" then
    for _, u in pairs(su_list) do
      if u and u.valid then
        local ok_f, uf = pcall(function() return u.force end)
        if not ok_f or not uf or uf.name == "enemy" then
          add_rec(seg_unit_info(u, nil))
        end
      end
    end
  end
  -- 2) 回退：通过 segment 实体反查 e.segmented_unit
  if #out == 0 then
    local flt = { force = "enemy", type = "segment" }
    if area then flt.area = area end
    for _, seg in pairs(safe_filter(surf, flt)) do
      if seg and seg.valid then
        local ok_u, parent = pcall(function() return seg.segmented_unit end)
        if ok_u and parent and parent.valid then
          add_rec(seg_unit_info(parent, seg.position))
        else
          add_rec(seg_unit_info(seg, seg.position))
        end
      end
    end
  end
  -- 3) 兼容旧版或测试替身中的 type="segmented-unit"
  if #out == 0 then
    local flt = { force = "enemy", type = "segmented-unit" }
    if area then flt.area = area end
    for _, u in pairs(safe_filter(surf, flt)) do
      add_rec(seg_unit_info(u, nil))
    end
  end
  return out
end

--- 虫巢 / 虫塔 / 格莱巴五足怪 / 火山星毁灭者按区块汇总：
--- {bases = {{x, y, spawners, worms, spiders, demolishers}...}, evolution, peaceful, expansion, pollution}
function D.enemies(args)
  local surf = util.surface(args.surface)
  local c = util.pos(args.center or { 0, 0 })
  local r = tonumber(args.radius) or 600
  local area = { { c.x - r, c.y - r }, { c.x + r, c.y + r } }
  local by, points = {}, {}
  local etypes = { "unit-spawner", "turret" }
  if prototypes.entity["small-stomper-pentapod"] or prototypes.entity["small-strafer-pentapod"] then
    etypes[#etypes + 1] = "spider-unit"
  end
  for _, e in pairs(safe_filter(surf, { area = area, force = "enemy", type = etypes })) do
    if args.raw then points[#points + 1] = { e.position.x, e.position.y } end
    local k = math.floor(e.position.x / 32) .. ":" .. math.floor(e.position.y / 32)
    local b = by[k]
    if not b then
      b = { x = 0, y = 0, spawners = 0, worms = 0, spiders = 0, demolishers = 0, n = 0 }
      by[k] = b
    end
    b.x, b.y, b.n = b.x + e.position.x, b.y + e.position.y, b.n + 1
    if e.type == "unit-spawner" then
      b.spawners = b.spawners + 1
    elseif e.type == "spider-unit" then
      b.spiders = b.spiders + 1
    else
      b.worms = b.worms + 1
    end
  end
  for _, dm in ipairs(collect_demolishers(surf, area)) do
    if args.raw then points[#points + 1] = { dm.pos.x, dm.pos.y } end
    local k = math.floor(dm.pos.x / 32) .. ":" .. math.floor(dm.pos.y / 32)
    local b = by[k]
    if not b then
      b = { x = 0, y = 0, spawners = 0, worms = 0, spiders = 0, demolishers = 0, n = 0 }
      by[k] = b
    end
    b.x, b.y, b.n = b.x + dm.pos.x, b.y + dm.pos.y, b.n + 1
    b.demolishers = b.demolishers + 1
  end
  local out = {}
  for _, b in pairs(by) do
    local entry = { x = b.x / b.n, y = b.y / b.n, spawners = b.spawners, worms = b.worms }
    if b.spiders > 0 then entry.spiders = b.spiders end
    if b.demolishers > 0 then entry.demolishers = b.demolishers end
    out[#out + 1] = entry
  end
  local ms = game.map_settings
  return {
    points = args.raw and points or nil,
    bases = out, evolution = game.forces.enemy.get_evolution_factor(surf), peaceful = surf.peaceful_mode,
    expansion = ms.enemy_expansion.enabled, pollution = ms.pollution.enabled,
  }
end

--- AI 建的建筑按 cell×cell 格汇总：{cells = {{x0, y0, x1, y1, n}...}}
--- scope = "polluters"（默认，产污染/孢子建筑）或 "all"（全部实质 AI 建筑，供福尔戈拉避雷与阿奎罗防冻用）。
function D.sites(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local cell = tonumber(args.cell) or 32
  local scope = args.scope or "polluters"
  local by = {}
  local list
  if scope == "all" then
    list = safe_filter(surf, { force = force })
  else
    -- 逐个过滤，防止老版本或原版无 agricultural-tower 原型时整批报错
    local types = {}
    for _, ty in ipairs(POLLUTERS) do
      if ty ~= "agricultural-tower" or (prototypes.entity and prototypes.entity["agricultural-tower"]) then
        types[#types + 1] = ty
      end
    end
    list = safe_filter(surf, { force = force, type = types })
  end
  for _, e in pairs(list) do
    local ok_site = S.is_ai_built(e)
    if ok_site and scope == "all" then
      local ty = e.type
      if SITE_ALL_SKIP_TYPES[ty] or not e.is_entity_with_health then
        ok_site = false
      end
    end
    if ok_site then
      local k = math.floor(e.position.x / cell) .. ":" .. math.floor(e.position.y / cell)
      local b = by[k]
      local bb = e.bounding_box
      if not b then
        b = { x0 = bb.left_top.x, y0 = bb.left_top.y, x1 = bb.right_bottom.x, y1 = bb.right_bottom.y, n = 0 }
        by[k] = b
      end
      b.x0 = math.min(b.x0, bb.left_top.x); b.y0 = math.min(b.y0, bb.left_top.y)
      b.x1 = math.max(b.x1, bb.right_bottom.x); b.y1 = math.max(b.y1, bb.right_bottom.y)
      b.n = b.n + 1
    end
  end
  local out = {}
  for _, b in pairs(by) do out[#out + 1] = b end
  -- 同步返回地表已有的己方电线杆坐标（上限 128），供无主总线的新星球场地自动接电
  local poles = {}
  for _, p in pairs(safe_filter(surf, { force = force, type = "electric-pole" })) do
    if p.valid then
      local bb = p.bounding_box
      poles[#poles + 1] = { math.floor(bb.left_top.x + 0.01), math.floor(bb.left_top.y + 0.01) }
      if #poles >= 128 then break end
    end
  end
  return { cells = out, scope = scope, poles = poles }
end

--- AI 炮塔与防御设施：{turrets, by_type, walls, gates, radars, lightning_attractors,
--- unpowered_lasers, unpowered_electric, unfueled_flamers, damaged, damaged_list, total, low, ghosts, wall_ghosts, lost, kills}
function D.turrets(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local low_at = tonumber(args.min) or 10
  local out, low = {}, 0
  local by_type = { gun = 0, laser = 0, flamethrower = 0, tesla = 0, rocket = 0, railgun = 0, artillery = 0 }
  local unpowered_lasers, unpowered_electric, unfueled_flamers = 0, 0, 0
  local walls, gates, radars, lightning_attractors = 0, 0, 0, 0
  local damaged, damaged_list = 0, {}
  -- 只查询当前游戏存在的实体类型，原版没有 lightning-attractor 时不报错
  local valid_types = {}
  for _, ty in ipairs(DEFENSE_TYPES) do
    if ty ~= "lightning-attractor" or prototypes.entity["lightning-rod"] or prototypes.entity["lightning-collector"] then
      valid_types[#valid_types + 1] = ty
    end
  end
  for _, e in pairs(safe_filter(surf, { force = force, type = valid_types })) do
    if S.is_ai_built(e) then
      local ty = e.type
      local hp_ratio = (e.health and e.max_health and e.max_health > 0)
        and (math.floor(e.health / e.max_health * 100) / 100) or 1
      if hp_ratio < 1 then
        damaged = damaged + 1
        if #damaged_list < 64 then
          damaged_list[#damaged_list + 1] = {
            x = util.round(e.position.x, 1), y = util.round(e.position.y, 1), name = e.name, hp = hp_ratio,
          }
        end
      end
      if ty == "ammo-turret" or ty == "electric-turret" or ty == "fluid-turret" or ty == "artillery-turret" then
        local a = ammo_of(e)
        local powered, fluid_n = nil, nil
        if ty == "ammo-turret" then
          if e.name == "rocket-turret" then
            by_type.rocket = by_type.rocket + 1
          elseif e.name == "railgun-turret" then
            by_type.railgun = by_type.railgun + 1
            powered = is_electric_connected(e)
            if powered == false then unpowered_electric = unpowered_electric + 1 end
          else
            by_type.gun = by_type.gun + 1
          end
          if a and a < low_at then low = low + 1 end
        elseif ty == "artillery-turret" then
          by_type.artillery = by_type.artillery + 1
          if a and a < math.min(low_at, 5) then low = low + 1 end
        elseif ty == "electric-turret" then
          if e.name == "tesla-turret" then
            by_type.tesla = by_type.tesla + 1
          else
            by_type.laser = by_type.laser + 1
          end
          powered = is_electric_connected(e)
          if powered == false then
            unpowered_electric = unpowered_electric + 1
            if e.name ~= "tesla-turret" then unpowered_lasers = unpowered_lasers + 1 end
          end
        elseif ty == "fluid-turret" then
          by_type.flamethrower = by_type.flamethrower + 1
          fluid_n = util.round(e.get_fluid_count(), 1)
          if fluid_n <= 0 then unfueled_flamers = unfueled_flamers + 1 end
        end
        out[#out + 1] = {
          x = e.position.x, y = e.position.y, name = e.name, ammo = a,
          hp = hp_ratio, powered = powered, fluid = fluid_n,
        }
      elseif ty == "wall" then
        walls = walls + 1
      elseif ty == "gate" then
        gates = gates + 1
      elseif ty == "radar" then
        radars = radars + 1
      elseif ty == "lightning-attractor" then
        lightning_attractors = lightning_attractors + 1
      end
    end
  end
  local ghosts, wall_ghosts = 0, 0
  for _, g in pairs(safe_filter(surf, { force = force, name = "entity-ghost" })) do
    local tags = g.tags
    if tags and tags.fai_job then
      local gt = g.ghost_type
      if gt == "ammo-turret" or gt == "electric-turret" or gt == "fluid-turret" or gt == "artillery-turret" then
        ghosts = ghosts + 1
      elseif gt == "wall" or gt == "gate" or gt == "radar" or gt == "lightning-attractor" then
        wall_ghosts = wall_ghosts + 1
      end
    end
  end
  local lost, kills = {}, 0
  local ks = force.get_kill_count_statistics(surf)
  for name, n in pairs(ks.output_counts) do lost[name] = n end
  for _, n in pairs(ks.input_counts) do kills = kills + n end
  return {
    turrets = out, total = #out, low = low, ghosts = ghosts, wall_ghosts = wall_ghosts,
    by_type = by_type, walls = walls, gates = gates, radars = radars,
    lightning_attractors = lightning_attractors,
    unpowered_lasers = unpowered_lasers, unpowered_electric = unpowered_electric,
    unfueled_flamers = unfueled_flamers,
    damaged = damaged, damaged_list = damaged_list,
    lost = lost, kills = kills,
  }
end

--- 多弹种补弹：按炮塔接受的弹药类别过滤，支持 items_by_turret = { [炮塔名] = { item, min, fill } }，
--- 同时完全向后兼容单弹种 args.item。默认不自动把普通火箭升级为爆炸火箭（防友伤溅射），除非 allow_explosive=true。
function D.rearm(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local default_item = args.item or "firearm-magazine"
  local by_turret = type(args.items_by_turret) == "table" and args.items_by_turret or nil
  if not by_turret and not prototypes.item[default_item] then
    error("没有弹药 " .. tostring(default_item))
  end
  if by_turret then
    for _, cfg in pairs(by_turret) do
      if type(cfg) == "table" and cfg.item and not prototypes.item[cfg.item] then
        error("没有弹药 " .. tostring(cfg.item))
      end
    end
  end
  local default_min = tonumber(args.min) or 20
  local default_fill = tonumber(args.fill) or 50
  local mode = args.mode or "instant"
  local upgrade = args.upgrade_ammo and true or false
  local allow_explosive = args.allow_explosive and true or false

  local todo, put, upgraded = {}, 0, 0
  local by_item = {}
  local candidates = safe_filter(surf, { force = force, type = { "ammo-turret", "artillery-turret" } })
  for _, e in pairs(candidates) do
    if S.is_ai_built(e) then
      local cfg = by_turret and by_turret[e.name] or nil
      local item = (cfg and cfg.item) or default_item
      local minc = (cfg and tonumber(cfg.min)) or default_min
      local fill = (cfg and tonumber(cfg.fill)) or default_fill
      if item and prototypes.item[item] and turret_accepts_item(e, item) then
        local inv_id = ammo_inv_id(e)
        local inv = inv_id and e.get_inventory(inv_id) or nil
        local a = (inv and inv.get_item_count()) or 0
        local cur_name = nil
        if inv and not inv.is_empty() then
          for i = 1, #inv do
            if inv[i].valid_for_read then cur_name = inv[i].name; break end
          end
        end
        local want_rank = AMMO_RANK[item] or 0
        local cur_rank = cur_name and (AMMO_RANK[cur_name] or 0) or 0
        local do_upgrade = upgrade and cur_name ~= nil and cur_name ~= item and want_rank > cur_rank
        -- 火箭炮塔默认不把普通火箭升级为爆炸火箭，防止基地近距溅射自毁
        if do_upgrade and item == "explosive-rocket" and not allow_explosive then
          do_upgrade = false
        end
        if do_upgrade or a < minc then
          local it = do_upgrade and item or (cur_name or item)
          local want = do_upgrade and fill or (fill - a)
          if want > 0 then
            if mode == "instant" then
              if do_upgrade and inv then inv.clear(); upgraded = upgraded + 1 end
              local ins = e.insert { name = it, count = want }
              put = put + ins
              by_item[it] = (by_item[it] or 0) + ins
            elseif mode == "ghost" then
              if not e.item_request_proxy and inv_id then
                local stack_sz = (prototypes.item[it] and prototypes.item[it].stack_size) or 100
                local slots_plan = {}
                local rem = want
                local max_slots = inv and #inv or 1
                local rem_by_item = {}
                if do_upgrade and inv then
                  for i = 1, max_slots do
                    local stk = inv[i]
                    if stk and stk.valid_for_read and stk.count > 0 then
                      local sn = stk.name
                      rem_by_item[sn] = rem_by_item[sn] or {}
                      rem_by_item[sn][#rem_by_item[sn] + 1] = { inventory = inv_id, stack = i - 1, count = stk.count }
                    end
                  end
                end
                for i = 1, max_slots do
                  if rem <= 0 then break end
                  local cap = stack_sz
                  if not do_upgrade and inv then
                    local stk = inv[i]
                    if stk and stk.valid_for_read then
                      if stk.name == it and stk.count < stack_sz then
                        cap = stack_sz - stk.count
                      else
                        cap = 0
                      end
                    end
                  end
                  if cap > 0 then
                    local take = math.min(rem, cap)
                    slots_plan[#slots_plan + 1] = { inventory = inv_id, stack = i - 1, count = take }
                    rem = rem - take
                  end
                end
                local planned = want - rem
                if #slots_plan > 0 and planned > 0 then
                  local p = {
                    name = "item-request-proxy", position = e.position, force = force, target = e,
                    modules = { { id = { name = it }, items = { in_inventory = slots_plan } } },
                  }
                  if do_upgrade and next(rem_by_item) then
                    local rplan = {}
                    for _, rname in ipairs(util.sorted_keys(rem_by_item)) do
                      rplan[#rplan + 1] = { id = { name = rname }, items = { in_inventory = rem_by_item[rname] } }
                    end
                    p.removal_plan = rplan
                  end
                  local proxy = surf.create_entity(p)
                  if proxy and proxy.valid then
                    if do_upgrade and next(rem_by_item) then upgraded = upgraded + 1 end
                    put = put + planned
                    by_item[it] = (by_item[it] or 0) + planned
                  end
                end
              end
            else
              if do_upgrade then upgraded = upgraded + 1 end
              todo[#todo + 1] = { e.position.x, e.position.y, want, it, do_upgrade }
            end
          end
        end
      end
    end
  end
  local out = { mode = mode, item = default_item, inserted = put, upgraded = upgraded }
  if next(by_item) then out.by_item = by_item end
  if mode == "character" then
    out.turrets = #todo
    if #todo > 0 then out.queued = A.enqueue_rearm(args.agent or "main", default_item, todo, surf.name) end
  end
  return out
end

--- 维修受损的 AI 防御设施（all=true 时含全部 AI 建筑）：
--- instant 直接回满血；ghost 统计待机器人维修的建筑；character 给 AI 角色排多点维修任务。
function D.repair(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local mode = args.mode or "instant"
  local flt = { force = force }
  if not args.all then
    local valid_types = {}
    for _, ty in ipairs(DEFENSE_TYPES) do
      if ty ~= "lightning-attractor" or prototypes.entity["lightning-rod"] or prototypes.entity["lightning-collector"] then
        valid_types[#valid_types + 1] = ty
      end
    end
    flt.type = valid_types
  end
  if args.area then flt.area = util.area(args.area) end
  local targets, repaired = {}, 0
  for _, e in pairs(safe_filter(surf, flt)) do
    if S.is_ai_built(e) and e.is_entity_with_health and e.health and e.max_health and e.health < e.max_health then
      if mode == "instant" then
        e.health = e.max_health
        repaired = repaired + 1
      else
        if #targets < 200 then
          targets[#targets + 1] = { e.position.x, e.position.y, e.name }
        end
      end
    end
  end
  local out = { mode = mode, damaged = (mode == "instant") and repaired or #targets, repaired = repaired }
  if mode == "character" and #targets > 0 then
    out.queued = A.enqueue_repair(args.agent or "main", targets, surf.name)
  elseif mode == "ghost" and #targets > 0 then
    out.note = "建设机器人会自动使用指令平台中的 repair-pack 维修受损建筑"
  end
  return out
end

--- 火山星毁灭者领地扫描（全 pcall 保护，原版/无毁灭者地表安全返回空结果）：
--- 返回 { surface, count, territories = {{id, bbox={x0,y0,x1,y1}, chunks={{cx,cy}...}, demolishers={{name,x,y,hp,max_hp}...}}...}, danger_boxes }
function D.demolisher_territories(args)
  local surf = util.surface(args.surface)
  local area = nil
  if args.center and args.radius then
    local c = util.pos(args.center)
    local r = tonumber(args.radius) or 600
    area = { { c.x - r, c.y - r }, { c.x + r, c.y + r } }
  elseif args.area then
    area = util.area(args.area)
  end
  local units = collect_demolishers(surf, area)
  local by_tid, order = {}, {}
  local fallback_id = 0
  for _, u in ipairs(units) do
    local pos = u.pos
    local cx, cy = math.floor(pos.x / 32), math.floor(pos.y / 32)
    local tid, chunks, bbox = nil, {}, nil
    local terr = u.territory
    if not terr then
      local ok_t, t2 = pcall(function()
        if surf.get_territory_for_chunk then
          return surf.get_territory_for_chunk({ cx, cy })
        end
        return nil
      end)
      if ok_t then terr = t2 end
    end
    if terr then
      local ok_c, c_list = pcall(function() return terr.get_chunks and terr.get_chunks() or nil end)
      if ok_c and type(c_list) == "table" and #c_list > 0 then
        local x0, y0, x1, y1 = 1e12, 1e12, -1e12, -1e12
        for _, cp in pairs(c_list) do
          local ccx = cp.x or cp[1]
          local ccy = cp.y or cp[2]
          if ccx and ccy then
            chunks[#chunks + 1] = { ccx, ccy }
            if ccx * 32 < x0 then x0 = ccx * 32 end
            if ccy * 32 < y0 then y0 = ccy * 32 end
            if (ccx + 1) * 32 > x1 then x1 = (ccx + 1) * 32 end
            if (ccy + 1) * 32 > y1 then y1 = (ccy + 1) * 32 end
          end
        end
        if x0 < x1 then
          bbox = { x0, y0, x1, y1 }
          tid = "t:" .. x0 .. ":" .. y0 .. ":" .. x1 .. ":" .. y1
        end
      end
    end
    if not tid then
      fallback_id = fallback_id + 1
      tid = "u:" .. tostring(u.id or fallback_id)
      local rad = DEMOLISHER_RADIUS_FALLBACK[u.name] or 112
      bbox = {
        util.round(pos.x - rad, 1), util.round(pos.y - rad, 1),
        util.round(pos.x + rad, 1), util.round(pos.y + rad, 1),
      }
    end
    local rec = by_tid[tid]
    if not rec then
      local ctr = { util.round((bbox[1] + bbox[3]) / 2, 1), util.round((bbox[2] + bbox[4]) / 2, 1) }
      rec = { id = tid, bbox = bbox, center = ctr, chunks = chunks, demolishers = {} }
      by_tid[tid] = rec
      order[#order + 1] = rec
    end
    rec.demolishers[#rec.demolishers + 1] = {
      name = u.name,
      x = util.round(pos.x, 1),
      y = util.round(pos.y, 1),
      hp = u.hp and util.round(u.hp, 0) or nil,
      max_hp = u.max_hp and util.round(u.max_hp, 0) or nil,
    }
  end
  local danger_boxes = {}
  for _, rec in ipairs(order) do
    danger_boxes[#danger_boxes + 1] = rec.bbox
  end
  return {
    surface = surf.name,
    count = #units,
    territories = order,
    danger_boxes = danger_boxes,
  }
end

--- 福尔戈拉避雷覆盖检测（全 pcall 保护）：
--- 扫描所有己方避雷针/避雷收集器保护半径与全部 AI 建筑，返回未覆盖实体列表与覆盖率。
function D.lightning_coverage(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local attractors = {}
  local has_attractor_proto = (prototypes.entity["lightning-rod"] ~= nil) or (prototypes.entity["lightning-collector"] ~= nil)
  if has_attractor_proto then
    for _, a in pairs(safe_filter(surf, { force = force, type = "lightning-attractor" })) do
      if a.valid then
        local r = attractor_range(a)
        attractors[#attractors + 1] = {
          x = util.round(a.position.x, 1),
          y = util.round(a.position.y, 1),
          name = a.name,
          range = r,
        }
      end
    end
  end
  local total_ai, covered, uncovered_count = 0, 0, 0
  local uncovered = {}
  local flt = { force = force }
  if args.area then flt.area = util.area(args.area) end
  for _, e in pairs(safe_filter(surf, flt)) do
    if e.valid and S.is_ai_built(e) and e.is_entity_with_health
      and not HAZARD_SKIP_TYPES[e.type] and e.type ~= "lightning-attractor" then
      total_ai = total_ai + 1
      local px, py = e.position.x, e.position.y
      local ok_cov = false
      for _, a in ipairs(attractors) do
        local dx, dy = px - a.x, py - a.y
        if dx * dx + dy * dy <= a.range * a.range then
          ok_cov = true
          break
        end
      end
      if ok_cov then
        covered = covered + 1
      else
        uncovered_count = uncovered_count + 1
        if #uncovered < 128 then
          uncovered[#uncovered + 1] = {
            x = util.round(px, 1), y = util.round(py, 1), name = e.name,
          }
        end
      end
    end
  end
  local pct = total_ai > 0 and util.round(covered / total_ai * 100, 1) or 100.0
  return {
    surface = surf.name,
    attractors = attractors,
    total_ai = total_ai,
    covered = covered,
    uncovered_count = uncovered_count,
    uncovered = uncovered,
    coverage_pct = pct,
  }
end

--- 阿奎罗冻伤与供热状态检测（全 pcall 保护）：
--- 扫描冻住的 AI 建筑、加热塔/反应堆温度与燃料、热管数量与低温热管数（<30℃）。
function D.thermal_status(args)
  local surf = util.surface(args.surface)
  local force = util.force()
  local total_ai, frozen_count = 0, 0
  local frozen, heat_sources = {}, {}
  local heat_pipes, cold_pipes = 0, 0
  local hot_pipes = args.include_pipes and {} or nil
  local flt = { force = force }
  if args.area then flt.area = util.area(args.area) end
  for _, e in pairs(safe_filter(surf, flt)) do
    if e.valid and S.is_ai_built(e) and not HAZARD_SKIP_TYPES[e.type] then
      total_ai = total_ai + 1
      if e.type == "heat-pipe" then
        heat_pipes = heat_pipes + 1
        local ok_t, temp = pcall(function() return e.temperature end)
        if ok_t and type(temp) == "number" then
          if temp < 30 then
            cold_pipes = cold_pipes + 1
          elseif hot_pipes and #hot_pipes < 256 then
            hot_pipes[#hot_pipes + 1] = { math.floor(e.position.x), math.floor(e.position.y), util.round(temp, 1) }
          end
        end
      elseif e.name == "heating-tower" or e.type == "reactor" then
        local temp, fuel = nil, nil
        pcall(function() temp = e.temperature end)
        pcall(function()
          local inv = e.get_fuel_inventory() or e.get_inventory(defines.inventory.fuel)
          if inv then fuel = inv.get_item_count() end
        end)
        heat_sources[#heat_sources + 1] = {
          x = util.round(e.position.x, 1),
          y = util.round(e.position.y, 1),
          name = e.name,
          temp = temp and util.round(temp, 1) or nil,
          fuel = fuel,
        }
      elseif is_entity_frozen(e) then
        frozen_count = frozen_count + 1
        if #frozen < 128 then
          local bb = e.bounding_box
          frozen[#frozen + 1] = {
            x = util.round(e.position.x, 1),
            y = util.round(e.position.y, 1),
            name = e.name,
            box = {
              math.floor(bb.left_top.x + 0.01),
              math.floor(bb.left_top.y + 0.01),
              math.ceil(bb.right_bottom.x - 0.01),
              math.ceil(bb.right_bottom.y - 0.01),
            },
          }
        end
      end
    end
  end
  local out = {
    surface = surf.name,
    total_ai = total_ai,
    frozen_count = frozen_count,
    frozen = frozen,
    heat_sources = heat_sources,
    heat_pipes = heat_pipes,
    cold_pipes = cold_pipes,
  }
  if hot_pipes then out.hot_pipes = hot_pipes end
  return out
end

local function surface_has_lightning(surf)
  if surf.name == "fulgora" then return true end
  if not (prototypes.entity["lightning-rod"] or prototypes.entity["lightning-collector"]) then return false end
  local ok, n = pcall(function() return surf.count_entities_filtered{ type = "lightning-attractor", limit = 1 } end)
  return ok and type(n) == "number" and n > 0
end

local function surface_requires_heating(surf)
  if surf.name == "aquilo" then return true end
  local ok, req = pcall(function()
    return surf.planet and surf.planet.prototype and surf.planet.prototype.entities_require_heating == true
  end)
  return ok and req == true
end

--- 每 30 秒查一次 AI 炮塔弹药、防御损伤，以及福尔戈拉避雷缺口 / 阿奎罗冻伤（母星与原版零额外开销）
function D.tick()
  if game.tick % 1800 ~= 0 then return end
  local cfgv = util.cfg() or {}
  local low_at = cfgv.low_ammo or 10
  local valid_types = {}
  for _, ty in ipairs(DEFENSE_TYPES) do
    if ty ~= "lightning-attractor" or prototypes.entity["lightning-rod"] or prototypes.entity["lightning-collector"] then
      valid_types[#valid_types + 1] = ty
    end
  end
  for _, surf in pairs(game.surfaces) do
    local low, empty, dmg = 0, 0, 0
    for _, e in pairs(safe_filter(surf, { force = util.force(), type = valid_types })) do
      if S.is_ai_built(e) then
        if e.type == "ammo-turret" or e.type == "artillery-turret" then
          local a = ammo_of(e) or 0
          local thresh = e.type == "artillery-turret" and math.min(low_at, 5) or low_at
          if a == 0 then empty = empty + 1 elseif a < thresh then low = low + 1 end
        end
        if e.is_entity_with_health and e.health and e.max_health and e.health < e.max_health * 0.85 then
          dmg = dmg + 1
        end
      end
    end
    if low + empty > 0 then
      Q.push("turret_low_ammo", { surface = surf.name, low = low, empty = empty },
        { key = "ammo:" .. surf.name, cooldown = 7200 })
    end
    if dmg >= 2 then
      Q.push("defense_damaged", { surface = surf.name, damaged = dmg },
        { key = "defdmg:" .. surf.name, cooldown = 7200 })
    end
    if surface_has_lightning(surf) then
      local ok_l, lc = pcall(D.lightning_coverage, { surface = surf.name })
      if ok_l and lc and lc.uncovered_count and lc.uncovered_count > 0 then
        Q.push("lightning_unprotected", {
          surface = surf.name, uncovered = lc.uncovered_count, coverage_pct = lc.coverage_pct,
        }, { key = "lightning:" .. surf.name, cooldown = 7200 })
      end
    end
    if surface_requires_heating(surf) then
      local ok_t, th = pcall(D.thermal_status, { surface = surf.name })
      if ok_t and th then
        local cold_towers = 0
        for _, hs in ipairs(th.heat_sources or {}) do
          if (hs.fuel ~= nil and hs.fuel == 0) or (hs.temp ~= nil and hs.temp < 60) then
            cold_towers = cold_towers + 1
          end
        end
        if (th.frozen_count and th.frozen_count > 0) or cold_towers > 0 then
          Q.push("entities_frozen", {
            surface = surf.name, frozen = th.frozen_count or 0, cold_towers = cold_towers,
          }, { key = "frozen:" .. surf.name, cooldown = 7200 })
        end
      end
    end
  end
end

return D

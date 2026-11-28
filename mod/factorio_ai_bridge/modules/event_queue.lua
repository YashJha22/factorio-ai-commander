-- 环形事件队列：科研完成、受袭（同区域 30 秒防抖合并）、缺电、任务完成、玩家 @ai 聊天等。
-- 外部通过 poll_events 一次性拉取并清空；所有状态都在 storage.event_queue 中。

local util = require("modules.util")

local Q = {}

Q.PRIO_LOW = 0
Q.PRIO_NORMAL = 1
Q.PRIO_HIGH = 2
Q.PRIO_CHAT = 3 -- 玩家聊天唤醒，最高优先级

function Q.init()
  storage.event_queue = storage.event_queue or {
    buf = {},        -- seq -> event
    first = 1,       -- 队首 seq
    last = 0,        -- 队尾 seq
    count = 0,       -- 队列内实际非空事件数
    dropped = 0,     -- 溢出丢弃计数
    cooldown = {},   -- key -> { until_tick, seq, suppressed }
    max_prio = 0,    -- 队列中最高优先级（用于外部快速判断是否需要唤醒）
  }
  local s = storage.event_queue
  if s.count == nil then
    local n = 0
    for i = s.first, s.last do if s.buf[i] then n = n + 1 end end
    s.count = n
  end
end

local function q() return storage.event_queue end

local function count()
  local s = q()
  if s.count == nil then
    local n = 0
    for i = s.first, s.last do if s.buf[i] then n = n + 1 end end
    s.count = n
  end
  return s.count
end

local function recompute_max_prio()
  local s = q()
  local m = 0
  for i = s.first, s.last do
    local ev = s.buf[i]
    if ev and ev.prio > m then m = ev.prio end
  end
  s.max_prio = m
end

--- 写入事件。
--- opts.key + opts.cooldown：冷却期内同 key 事件合并到已入队事件（count+1），已被取走则累计 suppressed。
--- opts.prio：优先级。
function Q.push(etype, data, opts)
  local s = q()
  local tick = game.tick
  opts = opts or {}
  local key = opts.key
  if key then
    local cd = s.cooldown[key]
    if cd and tick < cd.until_tick then
      local ev = s.buf[cd.seq]
      if ev then
        ev.count = ev.count + 1
        ev.last_tick = tick
        if opts.merge then opts.merge(ev.data, data) end
      else
        cd.suppressed = cd.suppressed + 1
      end
      return nil
    end
  end

  s.last = s.last + 1
  local seq = s.last
  local ev = { seq = seq, tick = tick, type = etype, prio = opts.prio or Q.PRIO_NORMAL, count = 1, data = data or {} }
  if key then
    local prev = s.cooldown[key]
    if prev and prev.suppressed > 0 then ev.data.suppressed_before = prev.suppressed end
    s.cooldown[key] = { until_tick = tick + (opts.cooldown or 0), seq = seq, suppressed = 0 }
  end
  s.buf[seq] = ev
  s.count = count() + 1
  if ev.prio > s.max_prio then s.max_prio = ev.prio end

  -- 环形：超过容量丢弃最旧的最低优先级事件（跳过 nil 空洞，尽量保留玩家聊天等高优事件）
  local cap = storage.config.max_events
  local need_recompute = false
  while s.count > cap do
    while s.first <= s.last and s.buf[s.first] == nil do s.first = s.first + 1 end
    if s.first > s.last then s.count = 0; break end
    local drop_seq, drop_prio = nil, nil
    for i = s.first, s.last do
      local cur = s.buf[i]
      if cur then
        if drop_prio == nil or cur.prio < drop_prio then
          drop_seq, drop_prio = i, cur.prio
          if drop_prio == Q.PRIO_LOW then break end
        end
      end
    end
    if not drop_seq then s.count = 0; break end
    if drop_prio >= s.max_prio then need_recompute = true end
    s.buf[drop_seq] = nil
    s.count = s.count - 1
    s.dropped = s.dropped + 1
    while s.first <= s.last and s.buf[s.first] == nil do s.first = s.first + 1 end
  end
  if need_recompute then recompute_max_prio() end
  return seq
end

--- 取出最多 max 条事件（先按优先级、再按时间），并从队列中清除。
function Q.pull(max, peek)
  local s = q()
  local out = {}
  for i = s.first, s.last do
    local ev = s.buf[i]
    if ev then out[#out + 1] = ev end
  end
  table.sort(out, function(a, b)
    if a.prio ~= b.prio then return a.prio > b.prio end
    return a.seq < b.seq
  end)
  max = max or #out
  local taken = {}
  for i = 1, math.min(max, #out) do taken[i] = out[i] end
  local dropped = s.dropped
  if not peek then
    for _, ev in ipairs(taken) do
      if s.buf[ev.seq] ~= nil then
        s.buf[ev.seq] = nil
        s.count = math.max(0, count() - 1)
      end
    end
    -- 压缩队首
    while s.first <= s.last and s.buf[s.first] == nil do s.first = s.first + 1 end
    if s.first > s.last then s.first = s.last + 1; s.count = 0 end
    s.dropped = 0
    recompute_max_prio()
  end
  local remaining = 0
  for i = s.first, s.last do if s.buf[i] then remaining = remaining + 1 end end
  if not peek then s.count = remaining end
  if peek then remaining = remaining - #taken end
  return { events = taken, remaining = remaining, dropped = dropped }
end

--- 轻量摘要：外部 200ms 轮询只调用这个，避免传输事件正文。
function Q.summary()
  local s = q()
  local n = 0
  for i = s.first, s.last do if s.buf[i] then n = n + 1 end end
  return { pending = n, last_seq = s.last, max_prio = s.max_prio, dropped = s.dropped }
end

--- 清理过期冷却记录（on_nth_tick 调用）
function Q.gc()
  local s = q()
  local tick = game.tick
  for k, cd in pairs(s.cooldown) do
    if tick >= cd.until_tick and cd.suppressed == 0 and s.buf[cd.seq] == nil then s.cooldown[k] = nil end
  end
end

---------------------------------------------------------------------------
-- 游戏事件处理
---------------------------------------------------------------------------

function Q.on_research_finished(e)
  local tech = e.research
  if not (tech and tech.valid) then return end
  if tech.force.name ~= storage.config.force then return end
  local force = tech.force
  local queue = {}
  for _, t in pairs(force.research_queue or {}) do queue[#queue + 1] = t.name end
  local unlocks = {}
  for _, ef in pairs(tech.prototype.effects or {}) do
    if ef.type == "unlock-recipe" then unlocks[#unlocks + 1] = ef.recipe end
  end
  Q.push("research_finished", { tech = tech.name, level = tech.level, next = queue[1], queue_len = #queue, unlocks = unlocks },
    { prio = Q.PRIO_NORMAL })
end

local function merge_damage(old, new)
  old.damage = (old.damage or 0) + (new.damage or 0)
  if new.cause and not old.cause then old.cause = new.cause end
  old.hits = (old.hits or 1) + 1
end

function Q.on_entity_damaged(e, agent_id)
  local ent = e.entity
  if not (ent and ent.valid) then return end
  local fname = ent.force.name
  if fname ~= storage.config.force then return end
  -- 友军伤害（自己阵营造成）不算受袭
  if e.force and e.force.name == fname then return end
  -- 零伤害（被护甲/抗性全挡）与开局飞船残骸（crash-site-*，自带起火受损）不算受袭，避免误报唤醒大模型
  if (e.final_damage_amount or 0) <= 0 then return end
  if string.sub(ent.name, 1, 11) == "crash-site-" then return end
  local p = ent.position
  local key = "attack:" .. ent.surface.index .. ":" .. math.floor(p.x / 64) .. ":" .. math.floor(p.y / 64)
  local cs = storage.event_queue.cooldown[key]
  if cs and game.tick < cs.until_tick then
    -- 冷却期内只做极轻的合并，避免高频伤害事件拖慢 UPS
    local ev = storage.event_queue.buf[cs.seq]
    if ev then
      ev.count = ev.count + 1
      ev.last_tick = game.tick
      ev.data.damage = (ev.data.damage or 0) + e.final_damage_amount
    else
      cs.suppressed = cs.suppressed + 1
    end
    return
  end
  local cause = e.cause
  Q.push("under_attack", {
    target = ent.name,
    pos = { x = util.round(p.x, 1), y = util.round(p.y, 1) },
    surface = ent.surface.name,
    damage = e.final_damage_amount,
    cause = cause and cause.valid and cause.name or nil,
    agent = agent_id,
  }, { key = key, cooldown = storage.config.damage_cooldown_ticks, prio = Q.PRIO_HIGH, merge = merge_damage })
end

function Q.on_entity_died(e)
  local ent = e.entity
  if not (ent and ent.valid) then return end
  if ent.force.name ~= storage.config.force then return end
  local p = ent.position
  local key = "died:" .. ent.surface.index .. ":" .. math.floor(p.x / 64) .. ":" .. math.floor(p.y / 64)
  Q.push("entity_destroyed", {
    name = ent.name,
    names = { [ent.name] = 1 },
    pos = { x = util.round(p.x, 1), y = util.round(p.y, 1) },
    surface = ent.surface.name,
    cause = e.cause and e.cause.valid and e.cause.name or nil,
  }, {
    key = key, cooldown = storage.config.damage_cooldown_ticks, prio = Q.PRIO_HIGH,
    merge = function(old, new)
      if not old.names then
        old.names = old.name and { [old.name] = 1 } or {}
      end
      old.names[new.name] = (old.names[new.name] or 0) + 1
    end,
  })
end

--- 玩家聊天：以 "@ai " 或 "!ai " 开头的消息以最高优先级入队。
function Q.on_console_chat(e)
  local msg = e.message
  if type(msg) ~= "string" then return end
  local head = string.lower(string.sub(msg, 1, 4))
  if head ~= "@ai " and head ~= "!ai " then return end
  local text = string.sub(msg, 5)
  local data = { text = text }
  if e.player_index then
    local player = game.get_player(e.player_index)
    if not player then return end
    local p = player.position
    data.player = player.name
    data.pos = { x = util.round(p.x, 1), y = util.round(p.y, 1) }
    data.surface = player.surface.name
  else
    -- 专用服务器控制台 / RCON 发出的聊天：没有玩家和位置
    data.player = "<server>"
  end
  Q.push("player_chat", data, { prio = Q.PRIO_CHAT })
  if storage.config.chat_ack then
    game.print({ "", storage.config.chat_prefix, " 收到 ", data.player, " 的需求，正在规划……" }, { color = storage.config.chat_color })
  end
end

--- 电力满足率告警（由 control.lua 每 5 秒调用，scanner 负责估算）
function Q.check_power(power)
  local threshold = storage.config.power_threshold
  for _, net in ipairs(power.networks) do
    if net.sampled > 0 and net.satisfaction < threshold then
      Q.push("low_power", {
        network = net.id,
        satisfaction = util.round(net.satisfaction, 2),
        sampled = net.sampled,
        low = net.low,
        surface = power.surface,
      }, { key = "low_power:" .. tostring(power.surface or "nauvis") .. ":" .. net.id, cooldown = storage.config.power_cooldown_ticks, prio = Q.PRIO_HIGH })
    end
  end
end

--- 科研队列为空且存在实验室时提醒（冷却 5 分钟）
function Q.check_research_idle()
  local force = util.force()
  if force.current_research then return end
  local surf = util.surface()
  if surf.count_entities_filtered { type = "lab", force = force, limit = 1 } == 0 then return end
  Q.push("research_idle", {}, { key = "research_idle", cooldown = 18000, prio = Q.PRIO_NORMAL })
end

return Q

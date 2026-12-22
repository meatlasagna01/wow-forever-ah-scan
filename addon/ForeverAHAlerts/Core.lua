-- Forever AH Alerts: checks live auction house prices against today's flip targets and says when
-- one is reached. It only reads prices. It never buys, sells, posts or cancels anything.
--
-- How a check works: one SearchForItemKeys request returns the lowest price of every tracked item
-- (up to 100 per request). An item at or under its buy price gets one follow-up search, to see how
-- many units are really on sale at that price and to leave out your own auctions.
local ADDON, ns = ...

local RECHECK = 60        -- seconds between repeat checks, only if turned on with /fah auto
local QUIET = 20          -- no automatic check within this long of your own search, post or purchase
local OPEN_DELAY = 1      -- let the auction house window finish its own first requests
local BROWSE_TIMEOUT = 10
local VERIFY_TIMEOUT = 5
local MAX_TRIES = 3
local MAX_KEYS = 100      -- the game may disconnect you above this
local STALE_HOURS = 26

local db
local entries = {}        -- one per row: { id, name, buy, sell, buyFrom, buyTo, sellFrom, sellTo, custom }
local live = {}           -- [item id] = { price = copper or nil, none = true, at = GetTime() }
local alerted = {}        -- ["id:buy" or "id:sell"] = price we last alerted at
local open = false
local scan                -- the check in progress
local verify = {}         -- item ids waiting for a follow-up search, in order
local queued = {}         -- [item id] = true while it is in that list
local verifying           -- { id, at } sent and waiting for an answer
local ownCall = false
local lastForeign, lastDone, nextTry = -1000, nil, 0

ns.entries, ns.live = entries, live

-- ---------------------------------------------------------------- helpers

local function say(msg)
  DEFAULT_CHAT_FRAME:AddMessage("|cffe8b84bAH Alerts:|r " .. msg)
end
ns.say = say

local function now() return GetServerTime() end

function ns.money(c)
  if not c then return "-" end
  c = math.floor(c + 0.5)
  local g, s, k = math.floor(c / 10000), math.floor(c / 100) % 100, c % 100
  local out = {}
  if g > 0 then out[#out + 1] = g .. "|cffffd700g|r" end
  if s > 0 then out[#out + 1] = s .. "|cffc7c7cfs|r" end
  if (k > 0 and g == 0) or #out == 0 then out[#out + 1] = k .. "|cffeda55fc|r" end
  return table.concat(out, " ")
end

-- "12g 50s", "1g20s5c" or "80s" to copper. A bare number is gold.
function ns.parseMoney(text)
  text = (text or ""):lower():gsub("%s", "")
  if text:match("^%d+%.?%d*$") then
    local v = math.floor(tonumber(text) * 10000 + 0.5)
    return v > 0 and v or nil
  end
  local total, rest = 0, text
  for _, u in ipairs({ { "g", 10000 }, { "s", 100 }, { "c", 1 } }) do
    local n, tail = rest:match("^(%d+)" .. u[1] .. "(.*)$")
    if n then total, rest = total + tonumber(n) * u[2], tail end
  end
  if rest ~= "" or total <= 0 then return nil end
  return total
end

function ns.window(from, to)
  if not from then return nil end
  local function h(t) return (date("%I %p", t):gsub("^0", "")) end
  return h(from) .. " to " .. h(to)
end

function ns.held(id)
  return C_Item.GetItemCount(id, true) or 0
end

-- ---------------------------------------------------------------- targets

function ns.rebuild()
  wipe(entries)
  local t = ForeverAHAlerts_Targets
  local time = now()
  if type(t) == "table" and t.format == 1 then
    for _, x in ipairs(t.items) do
      if x.sellTo > time then entries[#entries + 1] = x end
    end
  end
  local mine = {}
  for id, c in pairs(db.custom) do
    mine[#mine + 1] = { id = id, name = c.name, buy = c.buy, sell = c.sell, custom = true }
  end
  table.sort(mine, function(a, b) return a.name < b.name end)
  for _, x in ipairs(mine) do entries[#entries + 1] = x end
end

function ns.targetsLine()
  local t = ForeverAHAlerts_Targets
  if type(t) ~= "table" or t.format ~= 1 or t.built == 0 then
    return "No flip targets yet. Run the updater, then type /reload.", true
  end
  local hours = (now() - t.built) / 3600
  local age = hours < 1 and "under an hour old" or ("%d hour%s old"):format(hours, hours < 2 and "" or "s")
  if hours > STALE_HOURS then
    return ("Targets are %s. Check the updater, then type /reload."):format(age), true
  end
  return ("Targets are %s%s."):format(age, t.preview and " (early preview, final after 9 AM Eastern)" or ""), false
end

-- What an entry says to do at a price: "buy", "sell" or nil.
function ns.state(e)
  local p = live[e.id]
  if not p or not p.price then return nil end
  local time = now()
  if e.sell and p.price >= e.sell then return "sell" end
  -- Once the sell window has opened it is too late to buy for this flip.
  if e.buy and p.price <= e.buy and not (e.sellFrom and time >= e.sellFrom) then return "buy" end
end

-- ---------------------------------------------------------------- alerts

local function evaluate(id, verified)
  local fired = {}
  local seen = {}
  for _, e in ipairs(entries) do
    if e.id == id then
      local st = ns.state(e)
      local p = live[id]
      if st == "buy" and not verified and not p.checked then
        seen.buy = true        -- hold the alert until the follow-up search answers
        if not queued[id] then
          queued[id] = true
          verify[#verify + 1] = id
        end
      elseif st and not seen[st] then
        seen[st] = true
        local key = id .. ":" .. st
        local last = alerted[key]
        local better = not last or (st == "buy" and p.price < last * 0.99) or (st == "sell" and p.price > last * 1.01)
        if better and not (st == "sell" and db.ownedOnly and ns.held(id) == 0) then
          alerted[key] = p.price
          fired[#fired + 1] = { e = e, side = st, price = p.price, units = p.units, held = ns.held(id) }
        end
      end
    end
  end
  -- Forget an alert once the price has left the target, so coming back alerts again.
  for _, side in ipairs({ "buy", "sell" }) do
    if not seen[side] then alerted[id .. ":" .. side] = nil end
  end
  return fired
end

function ns.alertText(a)
  local s
  if a.side == "buy" then
    s = ("|cff4be08aBUY|r %s at %s (target %s)"):format(a.e.name, ns.money(a.price), ns.money(a.e.buy))
    if a.units then s = s .. (", %d at or under target"):format(a.units) end
  else
    s = ("|cffff9d4bSELL|r %s at %s (target %s)"):format(a.e.name, ns.money(a.price), ns.money(a.e.sell))
    s = s .. (a.held > 0 and (", you have %d"):format(a.held) or ", none in your bags or bank")
  end
  return s
end

function ns.fire(list)
  if #list == 0 then return end
  for _, a in ipairs(list) do say(ns.alertText(a)) end
  if db.sound then
    local play = PlaySound or (C_Sound and C_Sound.PlaySound)
    if play then pcall(play, SOUNDKIT and SOUNDKIT.RAID_WARNING or 8959, "Master") end
  end
  ns.popup(list)
end

local function setPrice(id, price, units, checked)
  live[id] = { price = price, none = price == nil, units = units, checked = checked, at = GetTime() }
end

-- ---------------------------------------------------------------- reading results

local function tracked()
  local set = {}
  for _, e in ipairs(entries) do set[e.id] = true end
  return set
end

-- Lowest price per tracked item in the current browse list, whoever asked for it.
local function readBrowse()
  local want, found, mixed = tracked(), {}, false
  for _, r in ipairs(C_AuctionHouse.GetBrowseResults()) do
    local id = r.itemKey.itemID
    if scan and not scan.ids[id] then mixed = true end
    if want[id] and r.minPrice and r.minPrice > 0 and (r.totalQuantity or 0) > 0 then
      if not found[id] or r.minPrice < found[id] then found[id] = r.minPrice end
    end
  end
  return found, want, mixed
end

local function applyBrowse(found)
  local fired = {}
  for id, price in pairs(found) do
    local old = live[id]
    -- A follow-up search is more exact than the list (it leaves out your own auctions).
    if not (old and old.checked and old.seen == price and GetTime() - old.at < RECHECK / 2) then
      setPrice(id, price)
    end
    for _, a in ipairs(evaluate(id)) do fired[#fired + 1] = a end
  end
  ns.fire(fired)
end

local function onBrowse()
  if not open then return end
  local found, want, mixed = readBrowse()
  -- Items we didn't ask for mean this list answers an earlier search, so keep waiting for ours.
  if scan and scan.sent and not mixed then
    if not C_AuctionHouse.HasFullBrowseResults() then
      applyBrowse(found)
      scan.more, scan.at = true, GetTime()
      ns.refresh()
      return
    end
    for id in pairs(want) do
      if scan.ids[id] and not found[id] then
        setPrice(id, nil)
        evaluate(id)
      end
    end
    scan.sent = false
    scan.batch = scan.batch + 1
    scan.tries = 0
    if not scan.batches[scan.batch] then
      scan, lastDone = nil, GetTime()
    end
  end
  applyBrowse(found)
  ns.refresh()
end

-- Price and units from an item's own listings, leaving out your auctions.
local function readListings(id, itemKey)
  local cheapest, prices = nil, {}
  if itemKey then
    for i = 1, C_AuctionHouse.GetNumItemSearchResults(itemKey) do
      local r = C_AuctionHouse.GetItemSearchResultInfo(itemKey, i)
      if r and r.buyoutAmount and not r.containsOwnerItem then
        prices[#prices + 1] = { r.buyoutAmount, r.quantity or 1 }
      end
    end
  else
    for i = 1, C_AuctionHouse.GetNumCommoditySearchResults(id) do
      local r = C_AuctionHouse.GetCommoditySearchResultInfo(id, i)
      local q = r and (r.quantity - (r.numOwnerItems or 0)) or 0
      if q > 0 then prices[#prices + 1] = { r.unitPrice, q } end
    end
  end
  local buy
  for _, e in ipairs(entries) do
    if e.id == id and e.buy then buy = math.max(buy or 0, e.buy) end
  end
  local units = 0
  for _, p in ipairs(prices) do
    if not cheapest or p[1] < cheapest then cheapest = p[1] end
    if buy and p[1] <= buy then units = units + p[2] end
  end
  return cheapest, units
end

local function onListings(id, itemKey)
  if not open or not tracked()[id] then return end
  local before = live[id]
  local price, units = readListings(id, itemKey)
  local count = itemKey and C_AuctionHouse.GetNumItemSearchResults(itemKey) or C_AuctionHouse.GetNumCommoditySearchResults(id)
  if verifying and verifying.id == id then verifying = nil end
  if queued[id] then
    queued[id] = nil
    for i = #verify, 1, -1 do if verify[i] == id then table.remove(verify, i) end end
  end
  if price or count == 0 then
    setPrice(id, price, units, true)
  else
    -- Only your own auctions are up: nothing to buy, but the price still counts for selling.
    setPrice(id, before and before.price, 0, true)
    live[id].onlyMine = true
  end
  live[id].seen = before and (before.seen or before.price)
  if live[id].onlyMine then
    alerted[id .. ":buy"] = nil
  else
    ns.fire(evaluate(id, true))
  end
  ns.refresh()
end

-- ---------------------------------------------------------------- sending requests

local function send(fn, ...)
  ownCall = true
  local ok, err = pcall(fn, ...)
  ownCall = false
  if not ok then ns.lastError = tostring(err) end
  return ok
end

local function sorts()
  return { { sortOrder = Enum.AuctionHouseSortOrder.Price, reverseSort = false } }
end

function ns.check(manual)
  if not open then
    if manual then say("Open the auction house first.") end
    return
  end
  if scan then return end
  ns.rebuild()
  local batches, seen = { {} }, {}
  for _, e in ipairs(entries) do
    if not seen[e.id] then
      seen[e.id] = true
      if #batches[#batches] >= MAX_KEYS then batches[#batches + 1] = {} end
      table.insert(batches[#batches], e.id)
    end
  end
  if #batches[1] == 0 then
    ns.refresh()
    return
  end
  ns.failed = nil
  scan = { batches = batches, batch = 1, tries = 0, ids = {} }
  ns.refresh()
end

local function sendBatch()
  local keys = {}
  scan.ids = {}
  for _, id in ipairs(scan.batches[scan.batch]) do
    keys[#keys + 1] = C_AuctionHouse.MakeItemKey(id)
    scan.ids[id] = true
  end
  scan.tries = scan.tries + 1
  scan.sent, scan.more, scan.at = true, false, GetTime()
  if not send(C_AuctionHouse.SearchForItemKeys, keys, sorts()) then scan.sent = false end
end

local function giveUp()
  scan, lastDone = nil, GetTime()
  ns.failed = true
  ns.refresh()
end

-- Runs a few times a second while the auction house is open; sends at most one request each time.
function ns.tick()
  if not open then return end
  local t = GetTime()
  if scan and scan.sent and t - scan.at > BROWSE_TIMEOUT then scan.sent = false end
  if verifying and t - verifying.at > VERIFY_TIMEOUT then
    -- No answer: alert on the list price rather than stay silent.
    local id = verifying.id
    verifying = nil
    if live[id] and live[id].price then
      live[id].checked, live[id].seen = true, live[id].price
      ns.fire(evaluate(id, true))
    end
    ns.refresh()
  end
  if t < nextTry or not C_AuctionHouse.IsThrottledMessageSystemReady() then return end

  if scan then
    if scan.sent and scan.more then
      scan.more = false
      send(C_AuctionHouse.RequestMoreBrowseResults)
    elseif not scan.sent then
      if scan.tries >= MAX_TRIES then giveUp() else sendBatch() end
    end
    return
  end
  if verifying then return end
  local id = table.remove(verify, 1)
  if id then
    queued[id] = nil
    verifying = { id = id, at = t }
    send(C_AuctionHouse.SendSearchQuery, C_AuctionHouse.MakeItemKey(id), sorts(), false)
    return
  end
  if db.repeatCheck and lastDone and t - lastDone >= RECHECK and t - lastForeign >= QUIET then ns.check() end
end

function ns.status()
  if not open then return "Open the auction house to check prices." end
  if scan then return "Checking prices..." end
  if ns.failed then return "The auction house didn't answer. Click Check now to try again." end
  if #entries == 0 then return "No open flips right now." end
  if lastDone then return ("Checked %d seconds ago."):format(GetTime() - lastDone) end
  return ""
end

-- ---------------------------------------------------------------- events

-- Your own searches, posts and purchases (or another addon's): stay out of the way for a while.
local function foreign()
  if ownCall then return end
  lastForeign = GetTime()
  if scan and scan.sent then
    scan.sent = false
    nextTry = lastForeign + 3
  end
end

local function hookCalls()
  for _, name in ipairs({ "SendBrowseQuery", "SearchForItemKeys", "SearchForFavorites" }) do
    if C_AuctionHouse[name] then hooksecurefunc(C_AuctionHouse, name, foreign) end
  end
  for _, name in ipairs({ "SendSearchQuery", "SendSellSearchQuery", "StartCommoditiesPurchase", "ConfirmCommoditiesPurchase",
                          "PlaceBid", "PostItem", "PostCommodity", "CancelAuction", "ReplicateItems" }) do
    if C_AuctionHouse[name] then
      hooksecurefunc(C_AuctionHouse, name, function()
        if not ownCall then lastForeign = GetTime() end
      end)
    end
  end
end

local ticker
local handlers = {}

function handlers.ADDON_LOADED(name)
  if name ~= ADDON then return end
  ForeverAHAlertsDB = type(ForeverAHAlertsDB) == "table" and ForeverAHAlertsDB or {}
  db = ForeverAHAlertsDB
  if db.sound == nil then db.sound = true end
  -- Off by default, so every check starts with you opening the auction house or clicking.
  if db.repeatCheck == nil then db.repeatCheck = false end
  if db.show == nil then db.show = true end
  if db.ownedOnly == nil then db.ownedOnly = false end
  db.custom = db.custom or {}
  ns.db = db
  hookCalls()
  ns.rebuild()
end

function handlers.PLAYER_LOGIN()
  local line = ns.targetsLine()
  say(("%d price target%s loaded. %s Type /fah for options."):format(#entries, #entries == 1 and "" or "s", line))
end

function handlers.AUCTION_HOUSE_SHOW()
  if open then return end
  open = true
  wipe(live)
  wipe(alerted)
  wipe(verify)
  wipe(queued)
  scan, verifying, lastDone, ns.failed = nil, nil, nil, nil
  nextTry = GetTime() + OPEN_DELAY
  if ticker then ticker:Cancel() end
  ticker = C_Timer.NewTicker(0.3, ns.tick)
  ns.check()
  if db.show then ns.showPanel() end
end

function handlers.AUCTION_HOUSE_CLOSED()
  if not open then return end
  open, scan, verifying = false, nil, nil
  if ticker then ticker:Cancel(); ticker = nil end
  ns.hidePanel()
end

handlers.AUCTION_HOUSE_BROWSE_RESULTS_UPDATED = onBrowse
handlers.AUCTION_HOUSE_BROWSE_RESULTS_ADDED = onBrowse
function handlers.AUCTION_HOUSE_BROWSE_FAILURE()
  if scan and scan.sent then
    scan.sent = false
    nextTry = GetTime() + 2
  end
end
function handlers.COMMODITY_SEARCH_RESULTS_UPDATED(id) onListings(id) end
function handlers.ITEM_SEARCH_RESULTS_UPDATED(itemKey) if itemKey then onListings(itemKey.itemID, itemKey) end end

local f = CreateFrame("Frame")
for e in pairs(handlers) do f:RegisterEvent(e) end
f:SetScript("OnEvent", function(_, event, ...) handlers[event](...) end)

-- ---------------------------------------------------------------- slash commands

local function help()
  say("commands")
  for _, l in ipairs({
    "/fah show: open or close the price list",
    "/fah check: check prices now (at the auction house)",
    "/fah buy [item link] 12g50s: alert at or under your own price",
    "/fah sell [item link] 20g: alert at or over your own price",
    "/fah clear [item link]: remove your own prices for an item (or: clear all)",
    "/fah sound, /fah auto, /fah owned: switch the sound, the check every minute (off at first), or sell alerts only for items you have",
    "/fah test: show a sample alert",
  }) do DEFAULT_CHAT_FRAME:AddMessage("  " .. l) end
end

local function toggle(key, label)
  db[key] = not db[key]
  say(label .. (db[key] and " is on." or " is off."))
end

local function onSlash(msg)
  msg = msg or ""
  local cmd, rest = msg:match("^%s*(%S*)%s*(.-)%s*$")
  cmd = cmd:lower()
  if cmd == "show" then
    ns.togglePanel()
  elseif cmd == "check" then
    ns.check(true)
  elseif cmd == "buy" or cmd == "sell" then
    local id = tonumber(rest:match("item:(%d+)") or rest:match("^(%d+)%s"))
    local name = rest:match("|h%[(.-)%]|h")
    local price = ns.parseMoney(rest:match("|h|r%s*(.+)$") or rest:match("|h%s+(.+)$") or rest:match("^%d+%s+(.+)$"))
    if not id or not price then
      say(("Type /fah %s, shift-click an item, then a price like 12g50s."):format(cmd))
      return
    end
    local c = db.custom[id] or {}
    c.name = name or c.name or C_Item.GetItemInfo(id) or ("Item " .. id)
    c[cmd] = price
    db.custom[id] = c
    ns.rebuild()
    alerted[id .. ":" .. cmd] = nil
    say(("%s: %s alert at %s."):format(c.name, cmd, ns.money(price)))
    if open then ns.check() end
    ns.refresh()
  elseif cmd == "clear" then
    local id = tonumber(rest:match("item:(%d+)") or rest:match("^(%d+)$"))
    if rest:lower() == "all" then
      wipe(db.custom)
      say("Removed all your own prices.")
    elseif id and db.custom[id] then
      say("Removed your prices for " .. db.custom[id].name .. ".")
      db.custom[id] = nil
    else
      say("No price of yours for that item. Type /fah clear and shift-click the item, or /fah clear all.")
    end
    ns.rebuild()
    ns.refresh()
  elseif cmd == "sound" then toggle("sound", "Alert sound")
  elseif cmd == "auto" then toggle("repeatCheck", "Checking every minute")
  elseif cmd == "owned" then toggle("ownedOnly", "Sell alerts only for items you have")
  elseif cmd == "test" then
    ns.fire({ { e = { name = "Sample Flask", buy = 350000 }, side = "buy", price = 338000, units = 12, held = 0 } })
  else
    help()
  end
end

SLASH_FOREVERAHALERTS1 = "/fah"
SLASH_FOREVERAHALERTS2 = "/ahalerts"
SlashCmdList.FOREVERAHALERTS = onSlash

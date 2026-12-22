-- Runs the addon against a simulated auction house: lua5.1 addon/test/sim.lua [Targets.lua]
local dir = arg[0]:match("^(.*)/") or "."
local SRC = dir .. "/../ForeverAHAlerts/"

-- ---------------------------------------------------------------- fake game
local clock, epoch = 100, 1797965000
local chat, sounds, timers, frames = {}, 0, {}, {}
function GetTime() return clock end
function GetServerTime() return math.floor(epoch + clock) end
date = os.date
function wipe(t) for k in pairs(t) do t[k] = nil end return t end
DEFAULT_CHAT_FRAME = { AddMessage = function(_, m) chat[#chat + 1] = m end }
SOUNDKIT = { RAID_WARNING = 8959 }
function PlaySound() sounds = sounds + 1 end
Enum = { AuctionHouseSortOrder = { Price = 0 } }
SlashCmdList = {}
function hooksecurefunc(t, k, f)
  local o = t[k]
  t[k] = function(...) local r = { o(...) }; f(...); return unpack(r) end
end
C_Timer = { NewTicker = function(_, f)
  local t = { f = f, Cancel = function(s) s.dead = true end }
  timers[#timers + 1] = t
  return t
end }
local bags = {}
C_Item = { GetItemCount = function(id) return bags[id] or 0 end, GetItemInfo = function() end }

-- Frames: any unknown method is accepted and does nothing.
local function widget()
  local w = { scripts = {}, shown = true, events = {} }
  function w:SetScript(k, f) self.scripts[k] = f end
  function w:RegisterEvent(e) self.events[e] = true end
  function w:Show() self.shown = true end
  function w:Hide() self.shown = false end
  function w:IsShown() return self.shown end
  function w:SetText(t) self.text = t end
  function w:GetStringWidth() return #(self.text or "") * 7 end
  function w:CreateTexture() return widget() end
  function w:CreateFontString() return widget() end
  return setmetatable(w, { __index = function(_, k)
    if k:match("^[A-Z]") then return function() end end
  end })
end
function CreateFrame(_, name)
  local w = widget()
  frames[#frames + 1] = w
  if name then _G[name] = w end
  return w
end
UIParent, GameTooltip = widget(), widget()

local function fire(event, ...)
  for _, f in ipairs(frames) do if f.events[event] then f.scripts.OnEvent(f, event, ...) end end
end

-- Auction house: house[id] = list of { price, qty, own }, answers arrive 0.5s after a request.
local house, results, pending, sent = {}, {}, {}, { browse = 0, search = 0 }
local mute, pageSize = false, 1000
local shown, full = 1000, true
local function later(f) pending[#pending + 1] = { at = clock + 0.5, f = f } end
local function row(id)
  local min, q = nil, 0
  for _, l in ipairs(house[id] or {}) do min = math.min(min or l[1], l[1]); q = q + l[2] end
  return min and { itemKey = { itemID = id }, minPrice = min, totalQuantity = q }
end
C_AuctionHouse = {
  IsThrottledMessageSystemReady = function() return #pending == 0 end,
  MakeItemKey = function(id) return { itemID = id } end,
  SearchForItemKeys = function(keys, sorts)
    assert(#keys <= 100 and #keys > 0 and sorts[1].sortOrder == 0)
    sent.browse = sent.browse + 1
    if mute then return end
    later(function()
      results = {}
      for _, k in ipairs(keys) do results[#results + 1] = row(k.itemID) end
      shown = pageSize
      full = #results <= shown
      fire("AUCTION_HOUSE_BROWSE_RESULTS_UPDATED")
    end)
  end,
  SendBrowseQuery = function()
    later(function() results = { row(999) }; full = true; fire("AUCTION_HOUSE_BROWSE_RESULTS_UPDATED") end)
  end,
  RequestMoreBrowseResults = function()
    later(function() shown = shown + pageSize; full = #results <= shown; fire("AUCTION_HOUSE_BROWSE_RESULTS_ADDED", {}) end)
  end,
  GetBrowseResults = function()
    local o = {}
    for i = 1, math.min(shown, #results) do o[i] = results[i] end
    return o
  end,
  HasFullBrowseResults = function() return full end,
  SendSearchQuery = function(key, _, sep)
    assert(sep ~= nil)
    sent.search = sent.search + 1
    if mute == "search" then return end
    later(function() fire("COMMODITY_SEARCH_RESULTS_UPDATED", key.itemID) end)
  end,
  GetNumCommoditySearchResults = function(id) return #(house[id] or {}) end,
  GetCommoditySearchResultInfo = function(id, i)
    local l = house[id][i]
    return { unitPrice = l[1], quantity = l[2], numOwnerItems = l[3] and l[2] or 0 }
  end,
}

local function run(seconds)
  local stop = clock + seconds
  while clock < stop do
    clock = clock + 0.1
    for i = #pending, 1, -1 do
      if pending[i].at <= clock then table.remove(pending, i).f() end
    end
    for _, t in ipairs(timers) do if not t.dead then t.f() end end
  end
end

-- ---------------------------------------------------------------- load
local ns = {}
local function load(path) assert(loadfile(path))("ForeverAHAlerts", ns) end
local function H(h) return epoch + h * 3600 end
load(arg[1] or SRC .. "Targets.lua")
local real = ForeverAHAlerts_Targets
ForeverAHAlerts_Targets = { format = 1, built = epoch - 7200, day = "", preview = false, items = {
  { id = 1, name = "Flask A", buy = 1000, sell = 1500, buyFrom = H(0), buyTo = H(2), sellFrom = H(6), sellTo = H(8), gain = 0.1 },
  { id = 2, name = "Herb B", buy = 1000, sell = 1500, buyFrom = H(0), buyTo = H(2), sellFrom = H(6), sellTo = H(8), gain = 0.1 },
  { id = 3, name = "Expired C", buy = 1000, sell = 1500, buyFrom = H(-9), buyTo = H(-7), sellFrom = H(-3), sellTo = H(-1), gain = 0.1 },
  { id = 4, name = "Late D", buy = 1000, sell = 1500, buyFrom = H(-6), buyTo = H(-4), sellFrom = H(-1), sellTo = H(1), gain = 0.1 },
} }
load(SRC .. "Core.lua")
load(SRC .. "UI.lua")

local n = 0
local function check(name, ok) n = n + 1; if not ok then error("FAILED: " .. name .. "\n" .. table.concat(chat, "\n"), 2) end; print("ok  " .. name) end
local function said(pat) for _, m in ipairs(chat) do if m:gsub("|c%x%x%x%x%x%x%x%x", ""):gsub("|r", ""):find(pat) then return true end end end
local function reset() chat = {}; sounds = 0 end
local function visit(seconds) fire("AUCTION_HOUSE_SHOW"); run(seconds or 6) end
local function leave() fire("AUCTION_HOUSE_CLOSED"); run(1); reset() end

fire("ADDON_LOADED", "ForeverAHAlerts"); fire("PLAYER_LOGIN")
check("login line counts open flips only", said("3 price targets loaded. Targets are 2 hours old"))
reset()

house = { [1] = { { 900, 5 }, { 990, 7 }, { 1200, 50 } }, [2] = { { 1600, 3 } }, [3] = { { 1, 1 } }, [4] = { { 900, 9 } } }
bags[2] = 20
visit()
check("buy alert with units at or under target", said("BUY Flask A at 9s .*12 at or under target"))
check("sell alert with held count", said("SELL Herb B at 16s .*you have 20"))
check("no alert for an expired flip", not said("Expired C"))
check("no buy alert once the sell window has opened", not said("BUY Late D"))
check("a sound played", sounds >= 1)
check("popup is up", ForeverAHAlertsPopup:IsShown())
check("price list is up", ForeverAHAlertsPanel:IsShown())

reset(); local before = sent.browse; run(300)
check("no repeat checks by default", sent.browse == before)
ns.check(true); run(5)
check("Check now checks once", sent.browse == before + 1)
SlashCmdList.FOREVERAHALERTS("auto"); run(60); reset(); before = sent.browse; run(130)
check("with /fah auto, rechecks every minute", sent.browse - before == 2)
check("same price does not alert again", #chat == 0)
house[1] = { { 800, 5 } }; run(65)
check("a clearly better price alerts again", said("BUY Flask A at 8s"))
reset(); house[1] = { { 1200, 5 } }; run(65); house[1] = { { 800, 5 } }; run(65)
check("leaving and coming back alerts again", said("BUY Flask A at 8s"))
leave()
check("list closes with the auction house", not ForeverAHAlertsPanel:IsShown())
before = sent.browse; run(120); check("no requests after closing", sent.browse == before)

house[1] = { { 900, 5, true }, { 1100, 5 } }; visit()
check("own auctions do not count as a buy", not said("BUY Flask A"))
leave()
house[1] = { { 900, 5, true } }; visit(); check("only own auctions: no buy", not said("BUY Flask A")); leave()

house[1] = nil; visit(); check("nothing listed: no alert", not said("Flask A") and ns.live[1].none); leave()

house[1] = { { 900, 5 } }; pageSize = 1; visit(10)
check("results over several pages", said("BUY Flask A") and said("SELL Herb B")); pageSize = 1000; leave()

fire("AUCTION_HOUSE_SHOW"); run(1.3); C_AuctionHouse.SendBrowseQuery({}); run(10)
check("your own search in the middle: retried", said("BUY Flask A") and not ns.live[1].none); leave()

mute = "all"; visit(45); check("no answer: gives up and says so", ns.status():find("didn't answer")); mute = false; leave()

mute = false; local s = C_AuctionHouse.SendSearchQuery
house[1] = { { 900, 5 } }; mute = "search"
C_AuctionHouse.SearchForItemKeys = (function(o) return function(...) local m = mute; mute = false; o(...); mute = m end end)(C_AuctionHouse.SearchForItemKeys)
visit(12); check("no follow-up answer: alerts on the list price", said("BUY Flask A at 9s")); mute = false; leave()

local cmd = SlashCmdList.FOREVERAHALERTS
local link = "|cff0070dd|Hitem:55:0:0|h[My Item]|h|r"
cmd("buy " .. link .. " 1g20s"); check("own buy price", said("My Item: buy alert at 1g 20s") and ForeverAHAlertsDB.custom[55].buy == 12000)
cmd("sell " .. link .. " 2.5"); check("own sell price in gold", ForeverAHAlertsDB.custom[55].sell == 25000)
reset(); house[55] = { { 11000, 2 } }; visit(); check("own price alerts", said("BUY My Item at 1g 10s")); leave()
cmd("buy nonsense"); check("bad command explained", said("shift%-click"))
cmd("clear " .. link); check("own price removed", not ForeverAHAlertsDB.custom[55])
reset(); bags[2] = 0; cmd("owned"); visit(); check("owned only: no sell alert without stock", not said("SELL Herb B")); leave(); cmd("owned")
reset(); cmd("test"); check("sample alert", said("BUY Sample Flask") and sounds == 1)
cmd(""); check("help", said("/fah show"))
check("money parsing", ns.parseMoney("12g50s") == 125000 and ns.parseMoney("80s") == 8000 and ns.parseMoney("5c") == 5
  and not ns.parseMoney("abc") and not ns.parseMoney("") and not ns.parseMoney("0") and not ns.parseMoney("5s2g"))
for _, r in ipairs(frames) do if r.entry then r.scripts.OnEnter(r) end end
check("tooltips", true)

ForeverAHAlerts_Targets = real
ns.rebuild(); check("the targets file loads (" .. #real.items .. " items)", real.format == 1 and #ns.entries <= #real.items)
ForeverAHAlerts_Targets = nil
ns.rebuild(); check("missing targets file is handled", #ns.entries == 0 and select(2, ns.targetsLine()))
print(n .. " checks passed")

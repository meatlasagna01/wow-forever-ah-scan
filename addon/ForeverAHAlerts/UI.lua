-- The price list beside the auction house and the alert popup.
local _, ns = ...

local ROW_H, WIDTH, MAX_ROWS = 18, 430, 24
local panel, popup
local rows = {}

local function solid(frame, r, g, b, a)
  local t = frame:CreateTexture(nil, "BACKGROUND")
  t:SetAllPoints()
  t:SetColorTexture(r, g, b, a)
  return t
end

local function label(parent, font, justify)
  local s = parent:CreateFontString(nil, "OVERLAY", font or "GameFontHighlightSmall")
  s:SetJustifyH(justify or "LEFT")
  s:SetWordWrap(false)
  return s
end

local COLS = { { "name", 10, 160, "LEFT" }, { "price", 174, 76, "RIGHT" }, { "buy", 254, 70, "RIGHT" },
               { "sell", 328, 70, "RIGHT" }, { "flag", 402, 22, "RIGHT" } }

local function cells(parent, font)
  local c = {}
  for _, col in ipairs(COLS) do
    local s = label(parent, font, col[4])
    s:SetPoint("LEFT", parent, "LEFT", col[2], 0)
    s:SetWidth(col[3])
    c[col[1]] = s
  end
  return c
end

local function tooltip(row)
  local e = row.entry
  if not e then return end
  GameTooltip:SetOwner(row, "ANCHOR_RIGHT")
  GameTooltip:SetText(e.name, 1, 1, 1)
  if e.custom then
    GameTooltip:AddLine("Your own price", 0.9, 0.72, 0.3)
  else
    GameTooltip:AddDoubleLine("Usually cheapest", ns.window(e.buyFrom, e.buyTo), 0.7, 0.7, 0.7, 1, 1, 1)
    GameTooltip:AddDoubleLine("Usually priciest", ns.window(e.sellFrom, e.sellTo), 0.7, 0.7, 0.7, 1, 1, 1)
    GameTooltip:AddDoubleLine("Expected profit after the cut", ("%.0f%%"):format(e.gain * 100), 0.7, 0.7, 0.7, 1, 1, 1)
  end
  local p = ns.live[e.id]
  if p and p.checked and e.buy and p.units then
    GameTooltip:AddDoubleLine("On sale at or under the buy price", tostring(p.units), 0.7, 0.7, 0.7, 1, 1, 1)
  end
  GameTooltip:AddDoubleLine("In your bags and bank", tostring(ns.held(e.id)), 0.7, 0.7, 0.7, 1, 1, 1)
  GameTooltip:Show()
end

local function makeRow(i)
  local r = CreateFrame("Frame", nil, panel)
  r:SetSize(WIDTH, ROW_H)
  r:SetPoint("TOPLEFT", panel, "TOPLEFT", 0, -48 - (i - 1) * ROW_H)
  r.bg = solid(r, 0, 0, 0, 0)
  r.c = cells(r)
  r:EnableMouse(true)
  r:SetScript("OnEnter", tooltip)
  r:SetScript("OnLeave", function() GameTooltip:Hide() end)
  rows[i] = r
  return r
end

local function build()
  panel = CreateFrame("Frame", "ForeverAHAlertsPanel", UIParent)
  panel:SetFrameStrata("HIGH")
  panel:SetClampedToScreen(true)
  panel:SetMovable(true)
  panel:EnableMouse(true)
  panel:RegisterForDrag("LeftButton")
  panel:SetScript("OnDragStart", panel.StartMoving)
  panel:SetScript("OnDragStop", function(self)
    self:StopMovingOrSizing()
    local point, _, rel, x, y = self:GetPoint()
    ns.db.pos = { point, rel, x, y }
  end)
  solid(panel, 0.05, 0.05, 0.07, 0.94)

  local title = label(panel, "GameFontNormal")
  title:SetPoint("TOPLEFT", 10, -10)
  title:SetText("AH Alerts")

  local close = CreateFrame("Button", nil, panel, "UIPanelCloseButton")
  close:SetPoint("TOPRIGHT", 0, 0)
  close:SetScript("OnClick", function() panel:Hide() end)

  local check = CreateFrame("Button", nil, panel, "UIPanelButtonTemplate")
  check:SetSize(90, 20)
  check:SetPoint("TOPRIGHT", -34, -6)
  check:SetText("Check now")
  check:SetScript("OnClick", function() ns.check(true) end)

  local head = CreateFrame("Frame", nil, panel)
  head:SetSize(WIDTH, 16)
  head:SetPoint("TOPLEFT", 0, -30)
  local h = cells(head, "GameFontDisableSmall")
  h.name:SetText("Item")
  h.price:SetText("Now")
  h.buy:SetText("Buy at")
  h.sell:SetText("Sell at")

  panel.status = label(panel, "GameFontDisableSmall")
  panel.status:SetPoint("BOTTOMLEFT", 10, 22)
  panel.status:SetWidth(WIDTH - 20)
  panel.age = label(panel, "GameFontDisableSmall")
  panel.age:SetPoint("BOTTOMLEFT", 10, 8)
  panel.age:SetWidth(WIDTH - 20)

  local since = 0
  panel:SetScript("OnUpdate", function(_, dt)
    since = since + dt
    if since >= 1 then
      since = 0
      panel.status:SetText(ns.status())
    end
  end)
  panel:Hide()
end

local RANK = { buy = 1, sell = 2 }

function ns.refresh()
  if not panel or not panel:IsShown() then return end
  local list = {}
  for i, e in ipairs(ns.entries) do
    local st = ns.state(e)
    local p = ns.live[e.id]
    if st == "buy" and p.checked and p.units == 0 then st = nil end   -- only your own auctions
    list[i] = { e = e, st = st, order = (RANK[st] or 3) * 1000 + i }
  end
  table.sort(list, function(a, b) return a.order < b.order end)
  local n = math.min(#list, MAX_ROWS)
  for i = 1, n do
    local r, x = rows[i] or makeRow(i), list[i]
    local e, p = x.e, ns.live[x.e.id]
    r.entry = e
    r.c.name:SetText(e.name)
    r.c.price:SetText(p and (p.price and ns.money(p.price) or "none listed") or "...")
    r.c.buy:SetText(ns.money(e.buy))
    r.c.sell:SetText(ns.money(e.sell))
    r.c.flag:SetText("")
    if x.st == "buy" then
      r.bg:SetColorTexture(0.1, 0.5, 0.25, 0.45)
      r.c.flag:SetText("|cff4be08aB|r")
    elseif x.st == "sell" then
      r.bg:SetColorTexture(0.6, 0.35, 0.05, 0.45)
      r.c.flag:SetText("|cffff9d4bS|r")
    else
      r.bg:SetColorTexture(1, 1, 1, i % 2 == 0 and 0.04 or 0)
    end
    r:Show()
  end
  for i = n + 1, #rows do rows[i]:Hide() end
  panel:SetSize(WIDTH, 48 + math.max(n, 1) * ROW_H + 42)
  panel.status:SetText(ns.status())
  local line, bad = ns.targetsLine()
  if #list > n then line = ("%d more not shown. "):format(#list - n) .. line end
  panel.age:SetText(line)
  if bad then panel.age:SetTextColor(1, 0.5, 0.4) else panel.age:SetTextColor(0.5, 0.5, 0.5) end
end

function ns.showPanel()
  if not panel then build() end
  panel:ClearAllPoints()
  local pos = ns.db.pos
  if pos then
    panel:SetPoint(pos[1], UIParent, pos[2], pos[3], pos[4])
  elseif AuctionHouseFrame then
    panel:SetPoint("TOPLEFT", AuctionHouseFrame, "TOPRIGHT", 6, 0)
  else
    panel:SetPoint("RIGHT", UIParent, "RIGHT", -40, 60)
  end
  panel:Show()
  ns.refresh()
end

function ns.hidePanel()
  if panel then panel:Hide() end
end

function ns.togglePanel()
  if panel and panel:IsShown() then
    ns.db.show = false
    panel:Hide()
    ns.say("The price list stays closed. /fah show opens it again. Alerts still work.")
  else
    ns.db.show = true
    ns.rebuild()
    ns.showPanel()
  end
end

-- ---------------------------------------------------------------- popup

local HOLD = 12

function ns.popup(list)
  if not popup then
    popup = CreateFrame("Frame", "ForeverAHAlertsPopup", UIParent)
    popup:SetFrameStrata("DIALOG")
    popup:SetPoint("TOP", UIParent, "TOP", 0, -120)
    solid(popup, 0.05, 0.05, 0.07, 0.95)
    local edge = popup:CreateTexture(nil, "ARTWORK")
    edge:SetColorTexture(0.91, 0.72, 0.29, 1)
    edge:SetPoint("TOPLEFT")
    edge:SetPoint("BOTTOMLEFT")
    edge:SetWidth(4)
    popup.lines = {}
    popup:EnableMouse(true)
    popup:SetScript("OnMouseUp", function(self) self:Hide() end)
    popup:SetScript("OnUpdate", function(self)
      if GetTime() > self.until_ then self:Hide() end
    end)
    popup:Hide()
  end
  -- Alerts that arrive while the popup is up are added to it.
  if not popup:IsShown() then popup.list = {} end
  for _, a in ipairs(list) do table.insert(popup.list, 1, a) end
  local n = math.min(#popup.list, 6)
  local wide = 300
  for i = 1, math.max(n, #popup.lines) do
    local s = popup.lines[i]
    if not s then
      s = label(popup, "GameFontNormalLarge")
      s:SetPoint("TOPLEFT", 18, -12 - (i - 1) * 24)
      popup.lines[i] = s
    end
    s:SetText(i <= n and ns.alertText(popup.list[i]) or "")
    wide = math.max(wide, s:GetStringWidth())
  end
  popup:SetSize(wide + 36, n * 24 + 20)
  popup.until_ = GetTime() + HOLD
  popup:Show()
end

local addonName, ns = ...
local data = ns.disenchantData
local DATA_ADDON = "RapidDisenchant_Data"
local dataLabel

local function DataReady()
    return data and data.schema == 1 and data.ready == true
        and type(data.items) == "table" and (data.count or 0) > 0
end

_G.RapidDisenchant_SetData = function(payload)
    data = payload
    ns.disenchantData = payload
end

local function EnsureDataLoaded()
    if DataReady() then return true end
    if C_AddOns and C_AddOns.LoadAddOn then
        C_AddOns.LoadAddOn(DATA_ADDON)
    elseif LoadAddOn then
        LoadAddOn(DATA_ADDON)
    end
    return DataReady()
end

local function DatabaseTimestamp()
    if not data or type(data.generatedAt) ~= "string" then return "未知" end
    local day, hour, minute = data.generatedAt:match("^(%d%d%d%d%-%d%d%-%d%d)T(%d%d):(%d%d)")
    if not day then return "未知" end
    return day .. " " .. hour .. ":" .. minute
end
local DISENCHANT = 13262
local ENCHANTING = 333
local NUM_BAGS = (Constants and Constants.InventoryConstants and Constants.InventoryConstants.NumBagSlots) or NUM_BAG_SLOTS or 4
local ROW_HEIGHT = 34
local VISIBLE_ROWS = 10
local state = { active = false, items = {}, selected = {}, filters = {}, offset = 0 }
local events = CreateFrame("Frame")
local window, action, status, scroll
local rows = {}
local pendingItems = {}
local protectionPending = {}
local pendingRefresh = false
local pendingProtectionDraw = false
local Refresh, ScheduleRefresh, UpdateAction
local db
local protectionWindow
local DrawProtection

local function InitializeDB()
    if type(RapidDisenchantDB) ~= "table" then RapidDisenchantDB = {} end
    db = RapidDisenchantDB
    if type(db.protectedItems) ~= "table" then db.protectedItems = {} end
end

local function IsProtected(itemID)
    return db and db.protectedItems[itemID] == true
end

local function Print(message)
    print("|cff66ccffRapidDisenchant:|r " .. message)
end

local function HasEnchanting()
    local first, second = GetProfessions()
    for _, index in pairs({ first, second }) do
        local _, _, _, _, _, _, skillLine = GetProfessionInfo(index)
        if skillLine == ENCHANTING then return true end
    end
    return false
end

local function CanDisenchant()
    if not HasEnchanting() then return false end
    if C_SpellBook then
        if C_SpellBook.IsSpellKnown and C_SpellBook.IsSpellKnown(DISENCHANT) then return true end
        if C_SpellBook.IsSpellInSpellBook and C_SpellBook.IsSpellInSpellBook(DISENCHANT) then return true end
        if C_SpellBook.ContainsAnyDisenchantSpell and C_SpellBook.ContainsAnyDisenchantSpell() then return true end
        return false
    end
    return IsPlayerSpell and IsPlayerSpell(DISENCHANT) or false
end

local function ItemKey(bag, slot, itemID, guid)
    return guid or (bag .. ":" .. slot .. ":" .. itemID)
end

local function ReadItem(bag, slot)
    local info = C_Container.GetContainerItemInfo(bag, slot)
    if not info or not info.hyperlink then return end
    if IsProtected(info.itemID) then return end
    if not DataReady() or data.items[info.itemID] ~= true then return end
    local name, link, quality, _, _, _, _, _, equipLoc, texture, _, classID, subclassID = C_Item.GetItemInfo(info.hyperlink)
    if not name then
        if not pendingItems[info.itemID] then
            pendingItems[info.itemID] = true
            C_Item.RequestLoadItemDataByID(info.itemID)
        end
        return
    end
    -- Require explicit Wowhead whitelist membership as well as equipment checks (2=Weapon, 4=Armor, 19=Profession).
    if (classID ~= 2 and classID ~= 4 and classID ~= 19) or quality < 2 or quality > 4 then return end
    if not equipLoc or equipLoc == "" or equipLoc == "INVTYPE_BAG" or equipLoc == "INVTYPE_TABARD" or equipLoc == "INVTYPE_BODY" then return end
    local location = ItemLocation:CreateFromBagAndSlot(bag, slot)
    local guid = C_Item.GetItemGUID(location)
    return {
        key = ItemKey(bag, slot, info.itemID, guid), bag = bag, slot = slot,
        itemID = info.itemID, guid = guid, name = name, link = link,
        quality = quality, equipLoc = equipLoc, texture = texture,
        classID = classID, subclassID = subclassID,
        level = C_Item.GetDetailedItemLevelInfo(info.hyperlink) or 0,
        locked = info.isLocked,
    }
end

local function Matches(item)
    local f = state.filters
    if f.slot then
        if f.slot == "INVTYPE_CHEST" then
            if item.equipLoc ~= "INVTYPE_CHEST" and item.equipLoc ~= "INVTYPE_ROBE" then return false end
        elseif item.equipLoc ~= f.slot then
            return false
        end
    end
    if f.armor == "WEAPON" then
        if item.classID ~= 2 then return false end
    elseif f.armor == "PROFESSION" then
        if item.classID ~= 19 then return false end
    elseif f.armor ~= nil then
        if item.classID ~= 4 or item.subclassID ~= f.armor then return false end
    end
    if f.quality and item.quality ~= f.quality then return false end
    if f.minLevel and item.level < f.minLevel then return false end
    if f.maxLevel and item.level > f.maxLevel then return false end
    return true
end

local function DrawRows()
    local maxOffset = math.max(0, #state.items - VISIBLE_ROWS)
    state.offset = math.max(0, math.min(state.offset, maxOffset))
    for index, row in ipairs(rows) do
        local item = state.items[state.offset + index]
        row.item = item
        if item then
            row.icon:SetTexture(item.texture)
            row.label:SetText(item.link)
            row.itemID:SetText(item.itemID)
            row.level:SetText(item.level)
            row.selection:SetShown(state.selected[item.key] == true)
            row:Show()
        else
            row:Hide()
        end
    end
    scroll:SetMinMaxValues(0, maxOffset)
    scroll:SetValue(state.offset)
    scroll:SetShown(maxOffset > 0)
end

UpdateAction = function()
    if not action or InCombatLockdown() then return end
    local target, count
    count = 0
    for _, item in ipairs(state.items) do
        if state.selected[item.key] then
            count = count + 1
            if not target and not item.locked and not IsProtected(item.itemID) then target = item end
        end
    end
    action:SetAttribute("type", nil)
    action:SetAttribute("spell", nil)
    action:SetAttribute("target-bag", nil)
    action:SetAttribute("target-slot", nil)
    local spell = C_Spell.GetSpellName(DISENCHANT)
    if DataReady() and target and spell and CanDisenchant() then
        -- Use secure spell+bag/slot targeting so a failed cast never falls through to /use (equipping gear).
        action:SetAttribute("type", "spell")
        action:SetAttribute("spell", spell)
        action:SetAttribute("target-bag", target.bag)
        action:SetAttribute("target-slot", target.slot)
        action:Enable()
    else
        action:Disable()
    end
    if dataLabel then
        dataLabel:SetText(DataReady() and ("数据库更新时间：" .. DatabaseTimestamp()) or "数据库尚未加载或尚未生成")
    end
    if not DataReady() then
        status:SetText("缺少可分解白名单，请确认已安装 RapidDisenchant_Data 或运行抓取脚本。")
    else
        status:SetText(("共 %d 件，已选 %d 件；每次点击分解一件"):format(#state.items, count))
    end
end

Refresh = function()
    if not state.active or not window or not window:IsShown() then return end
    -- Never change the target of a protected button during combat.
    if InCombatLockdown() then return end
    local found, visible = {}, {}
    for bag = 0, NUM_BAGS do
        for slot = 1, C_Container.GetContainerNumSlots(bag) do
            local item = ReadItem(bag, slot)
            if item and Matches(item) then
                found[item.key] = true
                visible[#visible + 1] = item
            end
        end
    end
    for key in pairs(state.selected) do
        if not found[key] then state.selected[key] = nil end
    end
    state.items = visible
    DrawRows()
    UpdateAction()
end

ScheduleRefresh = function()
    if pendingRefresh then return end
    pendingRefresh = true
    C_Timer.After(0, function()
        pendingRefresh = false
        Refresh()
    end)
end

local function ScheduleProtectionDraw()
    if pendingProtectionDraw or not DrawProtection then return end
    pendingProtectionDraw = true
    C_Timer.After(0, function()
        pendingProtectionDraw = false
        if protectionWindow and protectionWindow:IsShown() then
            DrawProtection()
        end
    end)
end

local function AnchorProtection(frame)
    frame:ClearAllPoints()
    local right = window and window:GetRight()
    local screenRight = UIParent:GetRight()
    if right and screenRight and (screenRight - right) < (frame:GetWidth() + 16) then
        frame:SetPoint("TOPRIGHT", window, "TOPLEFT", -12, 0)
    else
        frame:SetPoint("TOPLEFT", window, "TOPRIGHT", 12, 0)
    end
end

local function Label(parent, text, x, y)
    local label = parent:CreateFontString(nil, "OVERLAY", "GameFontNormal")
    label:SetPoint("TOPLEFT", x, y)
    label:SetText(text)
    return label
end

local function Button(parent, text, width, x, y, onClick)
    local button = CreateFrame("Button", nil, parent, "UIPanelButtonTemplate")
    button:SetSize(width, 26)
    button:SetPoint("TOPLEFT", x, y)
    button:SetText(text)
    button:SetScript("OnClick", function()
        if InCombatLockdown() then Print("战斗中无法修改选择或保护白名单。"); return end
        onClick()
    end)
    return button
end

local function ToggleProtection()
    if not protectionWindow then
        local frame = CreateFrame("Frame", "RapidDisenchantProtectionWindow", UIParent, "BasicFrameTemplateWithInset")
        protectionWindow = frame
        frame:SetSize(460, 430)
        frame:SetClampedToScreen(true)
        AnchorProtection(frame)
        frame:SetFrameStrata("FULLSCREEN_DIALOG")
        frame.TitleText:SetText("白名单")
        tinsert(UISpecialFrames, "RapidDisenchantProtectionWindow")
        Label(frame, "加入后隐藏该物品 ID 的所有装备（仅当前角色）", 20, -40)
        local input = CreateFrame("EditBox", nil, frame, "InputBoxTemplate")
        input:SetSize(290, 26)
        input:SetPoint("TOPLEFT", 25, -66)
        input:SetAutoFocus(false)
        input:SetMaxLetters(512)
        input:SetScript("OnEscapePressed", input.ClearFocus)
        local function Add()
            local text = strtrim(input:GetText())
            local id = tonumber(text:match("item:(%d+)") or text:match("^(%d+)$"))
            if not id or id <= 0 or id > 2147483647 then Print("请输入有效物品 ID 或物品链接。"); return end
            db.protectedItems[id] = true
            input:SetText("")
            input:ClearFocus()
            Refresh()
            DrawProtection()
        end
        input:SetScript("OnEnterPressed", function()
            if InCombatLockdown() then Print("战斗中无法修改选择或保护白名单。"); return end
            Add()
        end)
        Button(frame, "添加", 90, 335, -66, Add)
        local offset, ids = 0, {}
        local requested = {}
        local entries = {}
        for index = 1, 8 do
            local row = CreateFrame("Frame", nil, frame)
            row:SetSize(410, 32)
            row:SetPoint("TOPLEFT", 20, -106 - (index - 1) * 33)
            row.icon = row:CreateTexture(nil, "ARTWORK")
            row.icon:SetSize(28, 28)
            row.icon:SetPoint("LEFT", 0, 0)
            row.label = Label(row, "", 36, -8)
            row.label:SetWidth(290)
            row.label:SetJustifyH("LEFT")
            Button(row, "移除", 70, 335, -2, function()
                if not row.itemID then return end
                db.protectedItems[row.itemID] = nil
                Refresh()
                DrawProtection()
            end)
            row:EnableMouse(true)
            row:SetScript("OnEnter", function(self)
                if not self.itemID then return end
                GameTooltip:SetOwner(self, "ANCHOR_RIGHT")
                GameTooltip:SetHyperlink("item:" .. self.itemID)
            end)
            row:SetScript("OnLeave", function() GameTooltip:Hide() end)
            entries[index] = row
        end
        local counter = Label(frame, "", 20, -385)
        DrawProtection = function()
            wipe(ids)
            for id, protected in pairs(db.protectedItems) do
                if protected == true and type(id) == "number" then ids[#ids + 1] = id end
            end
            table.sort(ids)
            offset = math.max(0, math.min(offset, math.max(0, #ids - #entries)))
            for index, row in ipairs(entries) do
                local id = ids[offset + index]
                row.itemID = id
                row:SetShown(id ~= nil)
                if id then
                    local name = C_Item.GetItemInfo(id)
                    local icon = C_Item.GetItemIconByID(id)
                    row.icon:SetTexture(icon or "Interface\\Icons\\INV_Misc_QuestionMark")
                    if not name and not requested[id] then
                        requested[id] = true
                        protectionPending[id] = true
                        C_Item.RequestLoadItemDataByID(id)
                    end
                    row.label:SetText((name or "物品") .. " (" .. id .. ")")
                end
            end
            counter:SetText(("共 %d 项；滚轮查看，移除后重新参与筛选"):format(#ids))
        end
        frame:EnableMouseWheel(true)
        frame:SetScript("OnMouseWheel", function(_, delta)
            offset = offset - delta * 3
            DrawProtection()
        end)
        frame:SetScript("OnShow", function(self)
            AnchorProtection(self)
            DrawProtection()
        end)
        DrawProtection()
    elseif protectionWindow:IsShown() then
        protectionWindow:Hide()
    else
        AnchorProtection(protectionWindow)
        protectionWindow:Show()
    end
end

local function Dropdown(parent, x, y, width, options, field)
    local dropdown = CreateFrame("DropdownButton", nil, parent, "WowStyle1DropdownTemplate")
    dropdown:SetPoint("TOPLEFT", x, y)
    dropdown:SetSize(width + 25, 26)
    dropdown:SetDefaultText(options[1][1])
    dropdown:SetupMenu(function(_, rootDescription)
        for _, option in ipairs(options) do
            local text, value = option[1], option[2]
            rootDescription:CreateRadio(
                text,
                function() return state.filters[field] == value end,
                function()
                    if InCombatLockdown() then
                        Print("战斗中无法修改筛选条件。")
                        return
                    end
                    state.filters[field] = value
                    state.offset = 0
                    Refresh()
                end
            )
        end
    end)
    return dropdown
end

local function CreateWindow()
    window = CreateFrame("Frame", "RapidDisenchantWindow", UIParent, "BasicFrameTemplateWithInset")
    window:SetSize(660, 610)
    window:SetPoint("CENTER")
    window:SetFrameStrata("DIALOG")
    window.TitleText:SetText("快速分解")
    window:SetMovable(true)
    window:SetClampedToScreen(true)
    window:EnableMouse(true)
    window:RegisterForDrag("LeftButton")
    window:SetScript("OnDragStart", window.StartMoving)
    window:SetScript("OnDragStop", function(self)
        self:StopMovingOrSizing()
        if protectionWindow and protectionWindow:IsShown() then AnchorProtection(protectionWindow) end
    end)
    tinsert(UISpecialFrames, "RapidDisenchantWindow")

    Label(window, "部位", 22, -42)
    local slots = { { "全部部位" } }
    local slotFallbacks = { PROFESSION_TOOL = "专业工具", PROFESSION_GEAR = "专业配饰" }
    for _, token in ipairs({ "HEAD", "NECK", "SHOULDER", "CLOAK", "CHEST", "WRIST", "HAND", "WAIST", "LEGS", "FEET", "FINGER", "TRINKET", "WEAPON", "2HWEAPON", "WEAPONMAINHAND", "WEAPONOFFHAND", "HOLDABLE", "SHIELD", "RANGED", "RANGEDRIGHT", "THROWN", "PROFESSION_TOOL", "PROFESSION_GEAR" }) do
        local equipLoc = "INVTYPE_" .. token
        slots[#slots + 1] = { _G[equipLoc] or slotFallbacks[token] or token, equipLoc }
    end
    Dropdown(window, 22, -60, 165, slots, "slot")
    Label(window, "装备类型", 235, -42)
    Dropdown(window, 235, -60, 165, {
        { "全部类型" }, { "仅武器", "WEAPON" }, { "专业装备", "PROFESSION" }, { "布甲", 1 }, { "皮甲", 2 },
        { "锁甲", 3 }, { "板甲", 4 }, { "盾牌", 6 }, { "其他护甲", 0 },
    }, "armor")
    Label(window, "品质", 448, -42)
    Dropdown(window, 448, -60, 165, {
        { "全部品质" }, { ITEM_QUALITY2_DESC, 2 },
        { ITEM_QUALITY3_DESC, 3 }, { ITEM_QUALITY4_DESC, 4 },
    }, "quality")

    Label(window, "物品等级", 22, -105)
    for index, field in ipairs({ "minLevel", "maxLevel" }) do
        local box = CreateFrame("EditBox", nil, window, "InputBoxTemplate")
        box:SetSize(75, 24)
        box:SetPoint("TOPLEFT", 105 + (index - 1) * 105, -98)
        box:SetAutoFocus(false)
        box:SetNumeric(true)
        box:SetMaxLetters(4)
        box:SetScript("OnTextChanged", function(self, userInput)
            if not userInput then return end
            if InCombatLockdown() then
                local prev = state.filters[field]
                self:SetText(prev and tostring(prev) or "")
                Print("战斗中无法修改筛选条件。")
                return
            end
            state.filters[field] = tonumber(self:GetText())
            state.offset = 0
            ScheduleRefresh()
        end)
        box:SetScript("OnEscapePressed", box.ClearFocus)
        box:SetScript("OnEnterPressed", box.ClearFocus)
    end
    Label(window, "—", 188, -105)
    Label(window, "留空不限；左键选择，右键取消", 315, -105)
    dataLabel = Label(window, "", 22, -125)
    dataLabel:SetFontObject("GameFontHighlightSmall")
    dataLabel:SetText(DataReady() and ("数据库更新时间：" .. DatabaseTimestamp()) or "数据库尚未加载或尚未生成")
    Label(window, "背包装备（不含已穿戴装备）", 22, -142)
    Label(window, "物品 ID", 460, -142)
    Label(window, "物品等级", 548, -142)

    for index = 1, VISIBLE_ROWS do
        local row = CreateFrame("Button", nil, window)
        row:SetPoint("TOPLEFT", 22, -163 - (index - 1) * ROW_HEIGHT)
        row:SetSize(596, ROW_HEIGHT - 2)
        row:RegisterForClicks("LeftButtonUp", "RightButtonUp")
        row:SetHighlightTexture("Interface\\QuestFrame\\UI-QuestTitleHighlight")
        row.selection = row:CreateTexture(nil, "BACKGROUND")
        row.selection:SetAllPoints()
        row.selection:SetColorTexture(0.15, 0.5, 0.85, 0.4)
        row.icon = row:CreateTexture(nil, "ARTWORK")
        row.icon:SetSize(28, 28)
        row.icon:SetPoint("LEFT", 2, 0)
        row.label = row:CreateFontString(nil, "OVERLAY", "GameFontHighlight")
        row.label:SetPoint("LEFT", 38, 0)
        row.label:SetWidth(385)
        row.label:SetJustifyH("LEFT")
        row.itemID = row:CreateFontString(nil, "OVERLAY", "GameFontHighlight")
        row.itemID:SetPoint("RIGHT", -92, 0)
        row.itemID:SetWidth(75)
        row.itemID:SetJustifyH("RIGHT")
        row.level = row:CreateFontString(nil, "OVERLAY", "GameFontHighlight")
        row.level:SetPoint("RIGHT", -12, 0)
        row:SetScript("OnClick", function(self, button)
            if InCombatLockdown() or not self.item then return end
            state.selected[self.item.key] = button == "LeftButton" or nil
            DrawRows()
            UpdateAction()
        end)
        row:SetScript("OnEnter", function(self)
            if not self.item then return end
            GameTooltip:SetOwner(self, "ANCHOR_RIGHT")
            GameTooltip:SetBagItem(self.item.bag, self.item.slot)
            GameTooltip:Show()
        end)
        row:SetScript("OnLeave", function() GameTooltip:Hide() end)
        rows[index] = row
    end
    scroll = CreateFrame("Slider", nil, window)
    scroll:SetOrientation("VERTICAL")
    scroll:SetSize(12, VISIBLE_ROWS * ROW_HEIGHT - 8)
    scroll:SetPoint("TOPRIGHT", -20, -163)
    scroll:SetValueStep(1)
    scroll:SetObeyStepOnDrag(true)
    scroll:EnableMouse(true)
    local track = scroll:CreateTexture(nil, "BACKGROUND")
    track:SetAllPoints()
    track:SetColorTexture(0.1, 0.1, 0.1, 0.6)
    local thumb = scroll:CreateTexture(nil, "ARTWORK")
    thumb:SetSize(12, 32)
    thumb:SetColorTexture(0.55, 0.55, 0.55, 0.85)
    scroll:SetThumbTexture(thumb)
    scroll:SetScript("OnValueChanged", function(_, value)
        local offset = math.floor(value + 0.5)
        if state.offset ~= offset then state.offset = offset; DrawRows() end
    end)
    window:EnableMouseWheel(true)
    window:SetScript("OnMouseWheel", function(_, delta)
        state.offset = state.offset - delta * 3
        DrawRows()
    end)
    Button(window, "全选", 80, 22, -514, function()
        Refresh()
        for _, item in ipairs(state.items) do state.selected[item.key] = true end
        DrawRows()
        UpdateAction()
    end)
    Button(window, "取消全选", 90, 110, -514, function()
        wipe(state.selected)
        DrawRows()
        UpdateAction()
    end)
    Button(window, "加入白名单", 130, 208, -514, function()
        local count = 0
        for _, item in ipairs(state.items) do
            if state.selected[item.key] and not IsProtected(item.itemID) then
                db.protectedItems[item.itemID] = true
                count = count + 1
            end
        end
        if count == 0 then
            Print("请先选择要加入白名单的装备。")
            return
        end
        Refresh()
        if DrawProtection then DrawProtection() end
        Print(("已保护 %d 种物品，同 ID 装备均不再显示。"):format(count))
    end)
    Button(window, "白名单", 110, 346, -514, ToggleProtection)
    status = Label(window, "", 22, -564)
    status:SetFontObject("GameFontHighlightSmall")
    action = CreateFrame("Button", nil, window, "SecureActionButtonTemplate,UIPanelButtonTemplate")
    action:SetSize(140, 30)
    action:SetPoint("BOTTOMRIGHT", -24, 20)
    action:SetText("分解下一件")
    action:RegisterForClicks("AnyUp", "AnyDown")
    action:Disable()
    -- Hiding a protected button in combat is forbidden; a state driver handles it securely.
    RegisterStateDriver(action, "visibility", "[combat] hide; show")
    window:SetScript("OnShow", Refresh)
    window:SetScript("OnHide", function()
        if protectionWindow and protectionWindow:IsShown() then protectionWindow:Hide() end
    end)
end

local function Toggle()
    if not db then InitializeDB() end
    if not HasEnchanting() then
        Print("当前角色尚未学习附魔专业，无法使用快速分解。")
        return
    end
    if InCombatLockdown() then Print("战斗中无法打开或操作分解界面。"); return end
    EnsureDataLoaded()
    if not window then CreateWindow(); Refresh()
    elseif window:IsShown() then window:Hide()
    else window:Show() end
end

SLASH_RAPIDDISENCHANT1 = "/rd"
SLASH_RAPIDDISENCHANT2 = "/fj"
SlashCmdList.RAPIDDISENCHANT = Toggle

local function CheckProfession()
    local active = HasEnchanting()
    state.active = active
    if not active then
        wipe(state.selected)
        if protectionWindow and protectionWindow:IsShown() then protectionWindow:Hide() end
        if window and not InCombatLockdown() then window:Hide() end
    end
end

events:RegisterEvent("PLAYER_LOGIN")
events:RegisterEvent("SKILL_LINES_CHANGED")
events:RegisterEvent("BAG_UPDATE_DELAYED")
events:RegisterEvent("ITEM_DATA_LOAD_RESULT")
events:RegisterEvent("PLAYER_REGEN_ENABLED")
events:RegisterEvent("PLAYER_REGEN_DISABLED")
events:RegisterEvent("SPELLS_CHANGED")
events:RegisterEvent("ITEM_LOCK_CHANGED")
events:SetScript("OnEvent", function(_, event, arg1)
    if event == "PLAYER_REGEN_DISABLED" then
        if status then status:SetText("战斗中暂停分解，脱战后恢复。") end
        return
    end
    if event == "ITEM_DATA_LOAD_RESULT" then
        if pendingItems[arg1] then
            pendingItems[arg1] = nil
            ScheduleRefresh()
        end
        if protectionPending[arg1] then
            protectionPending[arg1] = nil
            if protectionWindow and protectionWindow:IsShown() then
                ScheduleProtectionDraw()
            end
        end
        return
    end
    if event == "PLAYER_LOGIN" or event == "SKILL_LINES_CHANGED" or event == "PLAYER_REGEN_ENABLED" then
        if not db then InitializeDB() end
        CheckProfession()
    end
    ScheduleRefresh()
end)

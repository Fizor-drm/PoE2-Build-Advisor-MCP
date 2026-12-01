-- PoB2 owns item parsing, slot validation, rune effects and calculations.
package.path = "./lua/?.lua;./lua/?/init.lua;" .. package.path
package.cpath = "./?.dll;./?.so;" .. package.cpath
arg = {}
local json = require("dkjson")
local function reply(value)
    io.stdout:write(json.encode(value), "\n")
    io.stdout:flush()
end

-- Keep stdout exclusive to JSON. HeadlessWrapper may read a console line
-- after startup errors, before the request loop exists.
print = function(...) end
local read = io.read
io.read = function() return nil end
dofile("HeadlessWrapper.lua")
io.read = read
assert(build and not launch.promptMsg, "PoB2 initialization failed")
assert(jit.version_num >= 20100, "LuaJIT 2.1 required")

local original
local function loadXml(xml)
    if GlobalCache and GlobalCache.cachedData then wipeGlobalCache() end
    loadBuildFromXML(xml, "Advisor")
    assert(not launch.promptMsg and build.calcsTab.mainOutput.Life, "PoB2 build load failed")
end

local function transfer(tab, item, current)
    local warnings, valid, free = {}, {}, {}
    local candidates = tab:GetValidRunesForItem(item)
    for _, rune in ipairs(candidates) do valid[rune.name] = true end
    for i = 1, #item.sockets do
        if not tab:IsSocketBoundRune(item, item.runes[i], candidates) then
            item.runes[i] = "None"
            table.insert(free, i)
        end
    end
    local nextSlot = 1
    local oldCandidates = current and tab:GetValidRunesForItem(current) or {}
    for _, rune in ipairs(current and current.runes or {}) do
        if rune ~= "None" then
            if current and tab:IsSocketBoundRune(current, rune, oldCandidates) then
                table.insert(warnings, "Socket-bound augment cannot transfer: " .. rune)
            elseif valid[rune] and free[nextSlot] then
                item.runes[free[nextSlot]] = rune
                nextSlot = nextSlot + 1
            else
                table.insert(warnings, "Could not transfer " .. rune)
            end
        end
    end
    item:UpdateRunes()
    item:BuildAndParseRaw()
    return warnings
end

local function change(req)
    local tab = build.itemsTab
    local name = req.equip_slot
    local slot = tab.slots[name]
    if not slot or (slot.nodeId and not build.spec.allocNodes[slot.nodeId]) then
        return {error="item_parse_failed", detail="Slot is unavailable on this build."}
    end
    local item = new("Item", req.item_text)
    if not item.base then return {error="item_parse_failed", detail="Unrecognized item base."} end
    local current = tab.items[slot.selItemId]
    if name:match("^Weapon") and current then
        local oldTags, newTags = current.base.tags, item.base.tags
        if (oldTags.twohand and newTags.onehand) or (oldTags.onehand and newTags.twohand) then
            return {error="weapon_set_transition_unsupported"}
        end
    end
    if not tab:IsItemValidForSlot(item, name) then
        return {error="item_parse_failed", detail="Item is incompatible with this slot."}
    end
    local before = assert(build:SaveDB("code"))
    local warnings = {}
    if req.socket_mode == "transfer_current" then warnings = transfer(tab, item, current) end
    local other = {}
    for _, s in ipairs(tab.orderedSlots) do
        if s ~= slot and s.selItemId ~= 0 then other[s.slotName] = s.selItemId end
    end
    tab:AddItem(item, true)
    slot:SetSelItemId(item.id)
    build.buildFlag = true
    runCallback("OnFrame")
    assert(not launch.promptMsg, "PoB2 item recalculation failed")
    for slotName, id in pairs(other) do
        if not tab.slots[slotName] or tab.slots[slotName].selItemId ~= id then
            return {error="weapon_set_transition_unsupported", detail="Another equipped slot would change."}
        end
    end
    if slot.selItemId ~= item.id then return {error="item_parse_failed", detail="PoB2 rejected the item."} end
    local after = assert(build:SaveDB("code"))
    if req.op == "eval" then loadXml(original) else original = after end
    return {before=before, after=after, warnings=warnings}
end

reply({ready=true})
for line in io.lines() do
    local ok, result = pcall(function()
        local req = assert(json.decode(line))
        if req.op == "load" then
            loadXml(req.xml)
            original = req.xml
            return {ok=true}
        end
        assert(original and (req.op == "eval" or req.op == "apply"))
        return change(req)
    end)
    if not ok then result = {error="pob_calc_failed", detail="PoB2 could not calculate this build or item."} end
    reply(result)
end

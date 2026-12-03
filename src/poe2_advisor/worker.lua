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

local function exportIndex()
    local tree = (main and main.tree and main.tree[latestTreeVersion]) or build.latestTree or build.spec.tree
    local classes = {}
    for id, cls in pairs(tree.classes) do
        local ascs = {}
        for aid, a in pairs(cls.classes or {}) do
            if aid ~= 0 then
                table.insert(ascs, {
                    id = aid,
                    name = a.name,
                    internal_id = a.internalId or "",
                    start_node_id = a.startNodeId,
                })
            end
        end
        table.insert(classes, {
            id = id,
            integer_id = cls.integerId or id,
            name = cls.name,
            start_node_id = cls.startNodeId,
            base_str = cls.base_str or 0,
            base_dex = cls.base_dex or 0,
            base_int = cls.base_int or 0,
            ascendancies = ascs,
        })
    end

    local nodes = {}
    for id, n in pairs(tree.nodes) do
        if type(id) == "number" and n.type ~= "OnlyImage" then
            local seen, conns = {}, {}
            for _, cid in ipairs(n.linkedId or {}) do
                if type(cid) == "number" and not seen[cid] then
                    seen[cid] = true
                    table.insert(conns, cid)
                end
            end
            table.sort(conns)
            local entry = {
                id = id,
                n = n.dn or n.name or "",
                t = n.type or "Normal",
                s = n.sd or n.stats or {},
                c = conns,
                a = n.isAttribute == true,
                asc = n.ascendancyName,
                mco = n.isMultipleChoiceOption == true,
            }
            if n.isAttribute and n.options then
                local opts = {}
                for k, v in pairs(n.options) do
                    opts[tostring(k)] = {
                        name = v.dn or v.name or "",
                        stats = v.sd or v.stats or {},
                    }
                end
                entry.o = opts
            end
            table.insert(nodes, entry)
        end
    end

    local gems = {}
    for gid, g in pairs(data.gems) do
        local sk = g.grantedEffectId and data.skills[g.grantedEffectId] or nil
        local lvls = {}
        local isRes = false
        if sk and sk.levels then
            for lvl, ldata in pairs(sk.levels) do
                if type(lvl) == "number" and type(ldata) == "table" then
                    local sf = ldata.spiritReservationFlat
                    local sp = ldata.spiritReservationPercent
                    if (sf and sf > 0) or (sp and sp > 0) then
                        isRes = true
                    end
                    lvls[tostring(lvl)] = {
                        r = ldata.levelRequirement or 0,
                        sf = sf,
                        sp = sp,
                    }
                end
            end
        end
        table.insert(gems, {
            id = gid,
            name = g.name or "",
            base_type_name = g.baseTypeName or g.name or "",
            game_id = g.gameId or gid,
            variant_id = g.variantId or "",
            granted_effect_id = g.grantedEffectId or "",
            gem_type = g.gemType or "",
            support = sk and sk.support == true or false,
            req_str = g.reqStr or 0,
            req_dex = g.reqDex or 0,
            req_int = g.reqInt or 0,
            natural_max_level = g.naturalMaxLevel or 20,
            is_reservation = isRes,
            levels = lvls,
        })
    end

    local quests = {}
    for _, q in ipairs(data.questRewards or {}) do
        local key = nil
        if q.useConfig ~= false then
            key = "quest" .. (q.Description or "") .. (q.Area or "") .. (q.Info or "")
        end
        table.insert(quests, {
            act = q.Act or 0,
            description = q.Description or "",
            area = q.Area or "",
            info = q.Info or "",
            stat = q.Stat,
            quest_points = q.questPoints or 0,
            area_level = q.AreaLevel or 0,
            use_config = q.useConfig ~= false,
            config_key = key,
        })
    end

    local configVars = {}
    if build.configTab and build.configTab.varControls then
        for k, _ in pairs(build.configTab.varControls) do
            table.insert(configVars, k)
        end
    end

    return {
        ok = true,
        target_version = build.targetVersion or liveTargetVersion,
        tree_version = (tree and tree.treeVersion) or latestTreeVersion,
        max_enemy_level = data.misc.MaxEnemyLevel or 85,
        classes = classes,
        nodes = nodes,
        gems = gems,
        quest_rewards = quests,
        config_vars = configVars,
    }
end

local function recalc(req)
    loadXml(req.xml)
    build.buildFlag = true
    runCallback("OnFrame")
    assert(not launch.promptMsg and build.calcsTab.mainOutput.Life, "PoB2 build recalculation failed")
    local saved = assert(build:SaveDB("code"))
    original = saved
    local out = build.calcsTab.mainOutput
    local used, ascUsed, secAscUsed, socketsUsed, ws1Used, ws2Used = build.spec:CountAllocNodes()
    local spirit = out.Spirit or 0
    local spiritUnreserved = out.SpiritUnreserved
    local spiritReserved = nil
    if spiritUnreserved ~= nil then
        spiritReserved = spirit - spiritUnreserved
    elseif out.SpiritReserved ~= nil then
        spiritReserved = out.SpiritReserved
    end
    return {
        ok = true,
        xml = saved,
        calc = {
            spirit = spirit,
            spirit_unreserved = spiritUnreserved,
            spirit_reserved = spiritReserved,
            spirit_reserved_output = out.SpiritReserved,
            str = out.Str or 0,
            dex = out.Dex or 0,
            int = out.Int or 0,
            req_str = out.ReqStr or 0,
            req_dex = out.ReqDex or 0,
            req_int = out.ReqInt or 0,
            extra_points = out.ExtraPoints or 0,
            extra_weapon_set_points = out.PassivePointsToWeaponSetPoints or 0,
            effective_enemy_level = build.configTab and build.configTab.enemyLevel or nil,
            max_enemy_level = data.misc.MaxEnemyLevel or 85,
            tree_version = build.spec and build.spec.treeVersion or nil,
            counts = {
                passive_used = used,
                ascendancy_used = ascUsed,
                secondary_ascendancy_used = secAscUsed,
                sockets_used = socketsUsed,
                weapon_set_1_used = ws1Used,
                weapon_set_2_used = ws2Used,
            },
        },
    }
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
        if req.op == "index" then
            return exportIndex()
        end
        if req.op == "recalc" then
            return recalc(req)
        end
        assert(original and (req.op == "eval" or req.op == "apply"))
        return change(req)
    end)
    if not ok then result = {error="pob_calc_failed", detail="PoB2 could not calculate this build or item."} end
    reply(result)
end

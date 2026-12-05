local ReadCollection = require("readcollection")
local ffiutil = require("ffi/util")
local lfs = require("libs/libkoreader-lfs")
local Collections = {
    to_be_read = "To Be Read", -- SimpleUI looks up this exact name.
    shared = "Condivisi con me",
}

-- Native collection settings persist the owner of each CWA entry in the same
-- write as the membership. The object identity distinguishes a manual re-add
-- from the original entry, even when it uses the same path.
local owned = setmetatable({}, { __mode = "k" })
for name, settings in pairs(ReadCollection.coll_settings) do
    for file, account in pairs(settings.cwasync_entries or {}) do
        local item = ReadCollection.coll[name][file]
        if item then owned[item] = account end
    end
end

local write = ReadCollection.write
function ReadCollection:write(updated)
    for name, settings in pairs(self.coll_settings) do
        if not updated or updated[1] or updated[name] then
            for file, account in pairs(settings.cwasync_entries or {}) do
                local item = self.coll[name][file]
                if not item or owned[item] ~= account then
                    settings.cwasync_entries[file] = nil
                end
            end
        end
    end
    return write(self, updated)
end

function Collections.shelfName(shelf)
    if shelf == ReadCollection.default_collection_name or shelf == Collections.to_be_read
            or shelf == Collections.shared or shelf:sub(1, 6) == "CWA / " then
        return "CWA / " .. shelf
    end
    return shelf
end

function Collections.hasManualEntry(path)
    path = ffiutil.realpath(path) or path
    for _, coll in pairs(ReadCollection.coll) do
        local item = coll[path]
        if item and not owned[item] then return true end
    end
    return false
end

function Collections.removeOwnedItem(account, name, path)
    path = ffiutil.realpath(path) or path
    local coll = ReadCollection.coll[name]
    local item = coll and coll[path]
    if item and owned[item] == account then ReadCollection:removeItem(path, name) end
end

function Collections.sync(account, wanted, yield_to_input, only_path)
    local updated = {}
    for name, settings in pairs(ReadCollection.coll_settings) do
        local coll = ReadCollection.coll[name]
        local wanted_files = wanted[name] or {}
        for file, owner in pairs(settings.cwasync_entries or {}) do
            if owner == account and (not only_path or only_path == file) then
                local item = coll[file]
                if not item or owned[item] ~= account then
                    settings.cwasync_entries[file] = nil
                    updated[name] = true
                elseif not wanted_files[file] then
                    ReadCollection:removeItem(file, name, true)
                    updated[name] = true
                end
            end
        end
    end

    for name, files in pairs(wanted) do
        for file in pairs(files) do
            local real = ffiutil.realpath(file)
            local attr = real and lfs.attributes(real)
            if attr and attr.mode == "file" then
                if not ReadCollection.coll[name] then
                    ReadCollection:addCollection(name)
                end
                if not ReadCollection:isFileInCollection(real, name) then
                    ReadCollection:addItem(real, name, attr)
                    local item = ReadCollection.coll[name][real]
                    if item then
                        owned[item] = account
                        local settings = ReadCollection.coll_settings[name]
                        settings.cwasync_entries = settings.cwasync_entries or {}
                        settings.cwasync_entries[real] = account
                        updated[name] = true
                    end
                end
            end
            yield_to_input()
        end
    end
    if next(updated) then ReadCollection:write(updated) end
end

return Collections

local Client = require("CWALibraryClient")
local Device = require("device")
local Library = require("CWALibrary")
local Registry = require("document/documentregistry")
local ffiutil = require("ffi/util")
local lfs = require("libs/libkoreader-lfs")

local Index = {}
local SKIP = { koreader = true, system = true, extensions = true, mrpackages = true }

function Index.scan(previous)
    local home = Device.home_dir or require("apps/filemanager/filemanagerutil").getHomeFolder()
    home = type(home) == "string" and (ffiutil.realpath(home) or home):gsub("/+$", "")
    if not home or not home:match("^/") then return {} end
    local files, folders = {}, { home }
    while #folders > 0 do
        local directory = table.remove(folders)
        local ok, entries, handle = pcall(lfs.dir, directory)
        if ok then
            for name in entries, handle do
                if name:sub(1, 1) ~= "." and not SKIP[name:lower()] and not name:lower():match("%.sdr$") then
                    local path = directory .. "/" .. name
                    local info = lfs.symlinkattributes(path)
                    if info and info.mode == "directory" then
                        folders[#folders + 1] = path
                    elseif info and info.mode == "file" and Registry:hasProvider(path) then
                        local old = previous[path]
                        if old and old.mtime == info.modification and old.size == info.size then
                            files[path] = old
                        else
                            files[path] = {
                                format = name:match("%.([^%.]+)$"),
                                hash = Client.checksum(path),
                                mtime = info.modification, size = info.size,
                            }
                        end
                    end
                end
            end
        end
    end
    return files
end

function Index.merge(plugin, books, files)
    local checksums, downloaded, used_paths = {}, {}, {}
    for _, book in ipairs(books) do
        local path = Library.localPath(plugin, book)
        if path then
            path = ffiutil.realpath(path) or path
            downloaded[book.uuid], used_paths[path] = path, true
        end
        local function index(format, checksum)
            if type(checksum) ~= "string" or checksum == "" then return end
            local key = format:lower() .. ":" .. checksum:lower()
            local other = checksums[key]
            checksums[key] = (other == nil or other == book.uuid) and book.uuid or false
        end
        for _, item in ipairs(type(book.formats) == "table" and book.formats or {}) do
            if type(item.format) == "string" then
                index(item.format, item.checksum)
                for _, checksum in ipairs(type(item.previous_checksums) == "table" and item.previous_checksums or {}) do
                    index(item.format, checksum)
                end
            end
        end
    end
    for path, file in pairs(files) do
        local uuid = type(file.hash) == "string" and file.format
            and checksums[file.format:lower() .. ":" .. file.hash:lower()]
        if uuid and not used_paths[path] and lfs.attributes(path, "mode") == "file" then
            used_paths[path] = true
            local open_path = downloaded[uuid]
            if not open_path or (not Library.isManaged(plugin, open_path) and path < open_path) then
                downloaded[uuid] = path
            end
        end
    end
    local entries = {}
    for _, book in ipairs(books) do
        entries[#entries + 1] = { book = book, local_path = downloaded[book.uuid] }
    end
    return entries
end

function Index.localEntries(plugin, books, files, account)
    local entries, known = {}, {}
    for _, entry in ipairs(Index.merge(plugin, books, files)) do
        known[tostring(entry.book.id)] = true
        if entry.local_path then entries[#entries + 1] = entry end
    end
    -- A library sync can finish before the catalog has ever been opened.
    for id, record in pairs(account and account.books or {}) do
        if not known[id] and not record.removed and lfs.attributes(record.path, "mode") == "file" then
            local title = record.path:match("([^/]+)%.[^./]+$") or record.path
            title = title:gsub(" %[CWA %d+%].*$", "")
            local book = {id = tonumber(id), uuid = record.uuid, title = record.title or title,
                authors = record.authors, series = record.series}
            entries[#entries + 1] = {book = book, local_path = record.path}
        end
    end
    return entries
end

return Index

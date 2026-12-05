local Json = require("json")
local http = require("socket.http")
local ltn12 = require("ltn12")
local lfs = require("libs/libkoreader-lfs")
local mime = require("mime")
local socketutil = require("socketutil")
local url = require("socket.url")
local util = require("util")

local Client = {}

local function decode(body)
    local reader = Json.decode
    return pcall(reader, body, type(reader) == "table" and reader.simple or nil)
end

local function secureSocket(request)
    local ffi = require("ffi")
    local https = require("ssl.https")
    -- LuaSec verifies the chain, but its stock HTTPS connector does not verify the host.
    ffi.cdef[[
        void *BIO_new_mem_buf(const void *buf, int len);
        int BIO_free(void *bio);
        void *PEM_read_bio_X509(void *bio, void *cert, void *callback, void *userdata);
        void X509_free(void *cert);
        int X509_check_host(void *cert, const char *name, size_t len, unsigned int flags, char **peername);
        int X509_check_ip_asc(void *cert, const char *ip, unsigned int flags);
    ]]
    local crypto = ffi.loadlib("crypto", "57")
    local create = https.tcp(request)
    return function()
        local conn = create()
        local connect = conn.connect
        function conn:connect(host, port)
            connect(self, host, port)
            local peer = self:getpeercertificate()
            local pem = peer and peer:pem()
            local bio = pem and crypto.BIO_new_mem_buf(pem, #pem)
            local matched = false
            if bio and bio ~= ffi.NULL then
                local cert = crypto.PEM_read_bio_X509(bio, nil, nil, nil)
                crypto.BIO_free(bio)
                if cert ~= ffi.NULL then
                    if host:find(":", 1, true) or host:match("^%d+%.%d+%.%d+%.%d+$") then
                        matched = crypto.X509_check_ip_asc(cert, host, 0) == 1
                    else
                        -- X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS
                        matched = crypto.X509_check_host(cert, host, #host, 4, nil) == 1
                    end
                    crypto.X509_free(cert)
                end
            end
            if not matched then
                self:close()
                return nil, "TLS certificate does not match the CWA server"
            end
            return 1
        end
        return conn
    end
end

function Client.serverAddress(value)
    if type(value) ~= "string" or value:find("[%s%c\\]") then return end
    local parsed = url.parse(value)
    if parsed and (parsed.scheme == "http" or parsed.scheme == "https") and parsed.host
            and parsed.host ~= "" and not (parsed.userinfo or parsed.query or parsed.fragment or parsed.params) then
        return (value:gsub("/+$", ""))
    end
end

local function request(config, address, sink, accept, body)
    local req = {
        url = address,
        redirect = false,
        sink = sink,
        headers = {
            authorization = "Basic " .. mime.b64(config.username .. ":" .. config.password),
            accept = accept,
            ["accept-encoding"] = "identity",
        },
    }
    if body then
        req.method = "PUT"
        req.source = ltn12.source.string(body)
        req.headers["content-type"] = "application/json"
        req.headers["content-length"] = tostring(#body)
    end
    if address:sub(1, 8) == "https://" then
        if http.PROXY then return nil, "HTTPS proxy is not supported" end
        req.cafile = "data/ca-bundle.crt"
        req.verify = "peer"
        req.create = secureSocket(req)
    end
    local ok, result, status, headers = pcall(http.request, req)
    if not ok then return nil, "request failed" end
    if not result then return nil, status or "request failed" end
    status = tonumber(status)
    if not status then return nil, "invalid HTTP response" end
    return status, nil, headers
end

local function requestJson(config, path, max_bytes, body, timeout)
    local chunks, bytes = {}, 0
    local function sink(chunk)
        if chunk then
            bytes = bytes + #chunk
            if bytes > max_bytes then return nil, "CWA response too large" end
            chunks[#chunks + 1] = chunk
        end
        return 1
    end
    socketutil:set_timeout(timeout or socketutil.LARGE_BLOCK_TIMEOUT, timeout or socketutil.LARGE_TOTAL_TIMEOUT)
    local status, err = request(config, config.server .. path, sink, "application/json", body)
    socketutil:reset_timeout()
    if not status then return nil, err end
    local ok, response = decode(table.concat(chunks))
    if status ~= 200 then
        return nil, "HTTP " .. status, status, ok and type(response) == "table" and response.error
    end
    if not ok or type(response) ~= "table" or response.version ~= 1 then
        return nil, "invalid CWA response"
    end
    return response
end

function Client.notebook(config, query, body)
    return requestJson(config, "/kosync/notebook" .. (query or ""), 12 * 1024 * 1024, body)
end

function Client.searchNotebook(config, request_id, question)
    if config.server:sub(1, 8) ~= "https://" then return nil, "HTTPS required" end
    return requestJson(config, "/kosync/notebook/search/" .. request_id .. "?format=rich", 128 * 1024,
        question and Json.encode{ question = question }, 10)
end

function Client.assistantTurn(config, rid, payload)
    if config.server:sub(1, 8) ~= "https://" then return nil, "HTTPS required" end
    return requestJson(config, "/kosync/assistant/" .. rid .. "?format=rich", 1024 * 1024, payload and Json.encode(payload), 10)
end

function Client.assistantSections(config, book, locations)
    if config.server:sub(1, 8) ~= "https://" then return nil, "HTTPS required" end
    return requestJson(config, "/kosync/assistant/book/" .. book.id .. "/sections?uuid=" .. url.escape(book.uuid)
        .. (locations and "&locations=1" or ""), 1024 * 1024)
end

function Client.sharedHighlights(config, hash, after, change)
    local path = "/kosync/notebook/shared?document=" .. hash .. "&after=" .. after
    return requestJson(config, path, 2 * 1024 * 1024, change and Json.encode(change))
end

function Client.readingActivity(config, payload)
    return requestJson(config, "/kosync/reading-activity", 2048, Json.encode(payload))
end

function Client.catalogDetails(config, book_id)
    return requestJson(config, "/kosync/library/" .. tostring(book_id), 128 * 1024)
end

function Client.syncFinished(config, books)
    return requestJson(config, "/kosync/library/finished", 128 * 1024, Json.encode{ books = books })
end

function Client.catalogShelves(config, book_id, change)
    return requestJson(config, "/kosync/library/" .. book_id .. "/shelves", 128 * 1024,
        change and Json.encode(change))
end

function Client.catalogShare(config, book_id, uuid, recipient_id)
    local path = "/kosync/library/" .. book_id .. "/share"
    if recipient_id then
        return requestJson(config, path, 2048, Json.encode{ uuid = uuid, recipient_id = recipient_id })
    end
    return requestJson(config, path .. "?uuid=" .. url.escape(uuid), 128 * 1024)
end

function Client.libraryCover(config, book_id)
    if type(book_id) ~= "number" or book_id < 1 or book_id % 1 ~= 0 then return end
    local chunks, bytes = {}, 0
    local function sink(chunk)
        if chunk then
            bytes = bytes + #chunk
            if bytes > 256 * 1024 then return nil, "cover too large" end
            chunks[#chunks + 1] = chunk
        end
        return 1
    end
    socketutil:set_timeout(2, 5)
    local status, _, headers = request(config, config.server .. "/opds/thumb_240_240/" .. book_id,
        sink, "image/jpeg,image/png,image/webp")
    socketutil:reset_timeout()
    if status == 200 and headers and (headers["content-type"] or ""):match("^image/") then
        return table.concat(chunks)
    end
end

function Client.searchZLibrary(config, query, page, filters)
    local path = "/kosync/catalog/zlibrary?covers=1&q=" .. url.escape(query) .. "&page=" .. page
    if filters then
        for _, language in ipairs(filters.languages) do path = path .. "&language=" .. url.escape(language) end
        if #filters.formats == 0 then path = path .. "&format=" end
        for _, book_format in ipairs(filters.formats) do path = path .. "&format=" .. url.escape(book_format) end
    end
    return requestJson(config, path, 512 * 1024)
end

function Client.zlibraryFilters(config)
    return requestJson(config, "/kosync/catalog/zlibrary/filters", 64 * 1024)
end

function Client.importZLibrary(config, token, start)
    -- The server may spend up to 25 s getting a link and another 45 s receiving the EPUB.
    return requestJson(config, "/kosync/catalog/zlibrary/import", 2048,
        Json.encode{ token = token, start = start }, start and 80 or nil)
end

function Client.externalCover(address)
    local parsed = type(address) == "string" and #address <= 2048 and url.parse(address)
    if not parsed or parsed.scheme ~= "https" or not parsed.host or parsed.userinfo
            or parsed.port or parsed.query or parsed.fragment or parsed.params
            or not address:match("^https://[%a%d%.%-]+/[%a%d/%%_.%-]+$")
            or not parsed.host:match("%.[a-zA-Z][%w%-]+$")
            or parsed.host:match("%.localhost$") or parsed.host:match("%.local$")
            or http.PROXY then
        return
    end
    local chunks, bytes, started = {}, 0, os.time()
    local req = {
        url = address,
        redirect = false,
        cafile = "data/ca-bundle.crt",
        verify = "peer",
        headers = { accept = "image/jpeg,image/png,image/webp", ["accept-encoding"] = "identity" },
        sink = function(chunk)
            if chunk then
                bytes = bytes + #chunk
                if bytes > 512 * 1024 or os.time() - started > 6 then return nil, "cover limit" end
                chunks[#chunks + 1] = chunk
            end
            return 1
        end,
    }
    socketutil:set_timeout(2, 5)
    local ok, result, status = pcall(function()
        req.create = secureSocket(req)
        return http.request(req)
    end)
    socketutil:reset_timeout()
    if not ok or not result or tonumber(status) ~= 200 then return end
    local data = table.concat(chunks)
    if data:sub(1, 3) == "\255\216\255" or data:sub(1, 8) == "\137PNG\r\n\26\n"
            or (data:sub(1, 4) == "RIFF" and data:sub(9, 12) == "WEBP") then
        return data
    end
end

function Client.fetch(config, browsing)
    socketutil:set_timeout(socketutil.LARGE_BLOCK_TIMEOUT, socketutil.LARGE_TOTAL_TIMEOUT)
    local sink, chunks = socketutil.table_sink()
    local path = browsing and "/kosync/library?catalog=1" or "/kosync/library?formats=epub"
    local status, err = request(config, config.server .. path, sink, "application/json")
    socketutil:reset_timeout()
    if not status then return nil, err end
    local body = table.concat(chunks)
    if status ~= 200 then
        local ok, payload = decode(body)
        return nil, "HTTP " .. status, status, ok and type(payload) == "table" and payload.error
    end
    return body
end

function Client.decodeFeed(body)
    local ok, payload = decode(body)
    if not ok or type(payload) ~= "table" or payload.version ~= 1 or type(payload.books) ~= "table"
            or type(payload.count) ~= "number" or #payload.books ~= payload.count then
        return nil, "invalid library feed"
    end
    local seen = {}
    for i = 1, payload.count do
        local book = payload.books[i]
        if type(book) ~= "table" or type(book.id) ~= "number" or book.id < 1 or book.id % 1 ~= 0
                or seen[book.id] or type(book.uuid) ~= "string" or book.uuid == "" then
            return nil, "invalid book in library feed"
        end
        seen[book.id] = true
    end
    return payload.books, nil, type(payload.shelves) == "table" and payload.shelves or nil
end

local function downloadAddress(server, path)
    if type(path) ~= "string" or path:sub(1, 1) ~= "/" or path:sub(2, 2) == "/"
            or path:find("[%s%c\\#]") then return end
    local prefix = url.parse(server).path
    if prefix and path:sub(1, #prefix + 1) == prefix .. "/" then
        return server:sub(1, #server - #prefix) .. path
    end
    return server .. path
end

local function hasZipEnd(file)
    -- The 22-byte end record can be followed by a comment of up to 65535 bytes.
    local size = file:seek("end")
    if not size or size < 22 or not file:seek("set", math.max(0, size - (22 + 65535))) then return false end
    local tail = file:read("*a")
    if not tail then return false end
    local offset = 1
    while true do
        offset = tail:find("PK\5\6", offset, true)
        if not offset or offset + 21 > #tail then return false end
        local low, high = tail:byte(offset + 20, offset + 21)
        if offset + 21 + low + 256 * high == #tail then return true end
        offset = offset + 4
    end
end

local function isEpub(path)
    local file = io.open(path, "rb")
    if not file then return false end
    local complete_zip = file:read(4) == "PK\3\4" and hasZipEnd(file)
    file:close()
    if not complete_zip then return false end
    local archive = require("ffi/archiver").Reader:new()
    if not archive:open(path) then return false end
    local mimetype, container
    for entry in archive:iterate() do
        if entry.mode == "file" then
            if entry.path == "mimetype" and entry.size == #"application/epub+zip" then
                mimetype = archive:extractToMemory("mimetype")
                if archive.err then break end
            elseif entry.path == "META-INF/container.xml" and entry.size > 0 then
                container = true
            end
        end
    end
    local valid = not archive.err and mimetype == "application/epub+zip" and container
    archive:close()
    return valid
end

function Client.download(config, format, path)
    local address = downloadAddress(config.server, format.url)
    if not address or type(format.size) ~= "number" or format.size < 1 or format.size % 1 ~= 0 then
        return nil, "missing or invalid download details"
    end
    local file, err = io.open(path, "wb")
    if not file then return nil, err end
    -- Keep the handle here so we can check both the final write and close.
    local bytes = 0
    local started = os.time()
    local function sink(chunk)
        if not chunk then return 1 end
        bytes = bytes + #chunk
        if os.time() - started > socketutil.FILE_TOTAL_TIMEOUT then return nil, "download timed out" end
        return file:write(chunk)
    end
    socketutil:set_timeout(socketutil.FILE_BLOCK_TIMEOUT, socketutil.FILE_TOTAL_TIMEOUT)
    local status, request_err, headers = request(config, address, sink, "application/epub+zip")
    socketutil:reset_timeout()
    local closed, close_err = file:close()
    local failure
    if not status then
        failure = request_err
    elseif status ~= 200 then
        failure = "HTTP " .. status
    elseif not closed then
        failure = close_err or "could not finish writing the file"
    else
        -- OPDS may embed metadata on export. Its Content-Length describes the
        -- exported file, while the library feed describes the stored copy.
        local length = headers and headers["content-length"]
        local expected_size = format.size
        if length then expected_size = length:match("^%d+$") and tonumber(length) end
        if bytes ~= expected_size or lfs.attributes(path, "size") ~= bytes then
            failure = "incorrect download size"
        elseif bytes ~= format.size and not isEpub(path) then
            failure = "exported download is not a valid EPUB"
        else
            return { size = bytes, checksum = Client.checksum(path) }
        end
    end
    os.remove(path)
    return nil, failure
end

function Client.checksum(path)
    local ok, checksum = pcall(util.partialMD5, path)
    if ok and type(checksum) == "string" and checksum ~= "" then return checksum:lower() end
end

return Client

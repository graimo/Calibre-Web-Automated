local Json = require("json")
local http = require("socket.http")
local lfs = require("libs/libkoreader-lfs")
local mime = require("mime")
local socketutil = require("socketutil")
local url = require("socket.url")
local util = require("util")

local Client = {}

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

local function request(config, address, sink, accept)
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
    if address:sub(1, 8) == "https://" then
        if http.PROXY then return nil, "HTTPS proxy is not supported" end
        req.cafile = "data/ca-bundle.crt"
        req.verify = "peer"
        req.create = secureSocket(req)
    end
    local ok, result, status = pcall(http.request, req)
    if not ok then return nil, "request failed" end
    if not result then return nil, status or "request failed" end
    status = tonumber(status)
    if not status then return nil, "invalid HTTP response" end
    return status
end

function Client.fetch(config)
    socketutil:set_timeout(socketutil.LARGE_BLOCK_TIMEOUT, socketutil.LARGE_TOTAL_TIMEOUT)
    local sink, chunks = socketutil.table_sink()
    local status, err = request(config, config.server .. "/kosync/library?formats=epub", sink, "application/json")
    socketutil:reset_timeout()
    if not status then return nil, err end
    local body = table.concat(chunks)
    if status ~= 200 then
        local ok, payload = pcall(Json.decode, body)
        return nil, "HTTP " .. status, status, ok and type(payload) == "table" and payload.error
    end
    return body
end

function Client.decodeFeed(body)
    local ok, payload = pcall(Json.decode, body)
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
    return payload.books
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
        if bytes > format.size then return nil, "download exceeds expected size" end
        if os.time() - started > socketutil.FILE_TOTAL_TIMEOUT then return nil, "download timed out" end
        return file:write(chunk)
    end
    socketutil:set_timeout(socketutil.FILE_BLOCK_TIMEOUT, socketutil.FILE_TOTAL_TIMEOUT)
    local status, request_err = request(config, address, sink, "application/epub+zip")
    socketutil:reset_timeout()
    local closed, close_err = file:close()
    if status == 200 and closed and lfs.attributes(path, "size") == format.size then
        return true, Client.checksum(path)
    end
    os.remove(path)
    return nil, close_err or (not status and request_err)
        or (status ~= 200 and "HTTP " .. status) or "incorrect download size"
end

function Client.checksum(path)
    local ok, checksum = pcall(util.partialMD5, path)
    if ok and type(checksum) == "string" and checksum ~= "" then return checksum:lower() end
end

return Client

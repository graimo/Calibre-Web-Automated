-- Run with Lua 5.1 or LuaJIT from the repository root.
package.path = 'koreader/plugins/cwasync.koplugin/?.lua;' .. package.path
local noop = function() end
local settings = {server = 'https://cwa.example', username = 'reader', password = 'test'}
-- The real SQLite driver returns an int64_t under LuaJIT. A numeric string
-- exercises the same requirement to normalize the value on plain Lua 5.1.
local id = jit and require('ffi').new('int64_t', 7) or '7'
local row = {id, 1, 1, 1600000000, 40, string.rep('a', 32), 'Fixture', 'Reader'}
local sent, writes = 0, 0
local conn = {close = noop, exec = noop, set_busy_timeout = noop}
function conn:prepare(sql)
    local stmt = {close = noop}
    function stmt:bind(start)
        self.row = (sql:find('p.rowid = ?', 1, true) or start == 0) and row or nil
        return self
    end
    function stmt:step() local result = self.row; self.row = nil; return result end
    return stmt
end
package.loaded['lua-ljsqlite3/init'] = {open = function() return conn end}
package.loaded.CWALibraryClient = {serverAddress = function(s) return s end, readingActivity = function(_, data)
    sent = sent + #data.pages; return {accepted = #data.pages} end}
package.loaded.datastorage = {getSettingsDir = function() return '.' end}
package.loaded['libs/libkoreader-lfs'] = {attributes = function() return 'file' end}
package.loaded['ui/network/manager'] = {isConnected = function() return true end}
package.loaded['ui/trapper'] = {wrap = function(_, f) f() end, dismissableRunInSubprocess = function(_, f) return true, f() end}
package.loaded['ui/uimanager'] = {getTime = function() return 1 end}
package.loaded['ui/widget/notification'] = {notify = noop}
package.loaded['ui/time'] = {s = tonumber}
package.loaded['ffi/util'] = {template = function(s) return s end}
package.loaded['ffi/sha2'] = {md5 = function(s) return s end}
package.loaded.util = {fixUtf8 = function(s) return s end}
package.loaded.gettext = function(s) return s end
package.loaded.logger = {warn = error, dbg = error}
G_reader_settings = {saveSetting = function(_, _, value)
    local _, cursor = next(value.activity_checkpoints)
    assert(type(cursor.rowid) == 'number' and cursor.rowid == 7)
    writes = writes + 1
end, flush = noop}
local activity = require('CWAReadingActivity')
activity.sync({settings = settings}, true)
activity.sync({settings = settings}, true)
assert(sent == 1 and writes == 1)
print('PASS: SQLite checkpoint is a plain Lua number and the next sync resumes correctly')

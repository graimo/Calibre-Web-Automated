-- Run with LuaJIT from the repository root. Exercise the citation button through Catalog.
package.path = 'koreader/plugins/cwasync.koplugin/?.lua;' .. package.path
local function noop() end
local widget = {new=function(_, spec) return spec end}
for _, m in ipairs({'CWACatalogIndex','CWACatalogViews','CWANotebook','CWALibraryCollections','CWALibraryStatus',
    'ffi/blitbuffer','ui/widget/buttondialog','ui/widget/container/centercontainer','ui/widget/confirmbox','ui/geometry',
    'ui/widget/imagewidget','ui/widget/inputdialog','ui/widget/menu','ui/network/manager','readcollection',
    'ui/renderimage','ui/size','ui/widget/textviewer','ui/widget/verticalgroup'}) do package.loaded[m] = widget end
package.loaded['ffi/blitbuffer'] = {Color8=noop}
local visible, reader, matches, notice
local saved = {['/a.epub']='/reading/a', ['/b.epub']='/reading/b'}
package.loaded.gettext = function(s) return s end
package.loaded['ffi/sha2'] = {md5=function() return 'account' end}
package.loaded['ffi/util'] = {}
package.loaded.util = {pathExists=function(path) return saved[path] ~= nil end}
package.loaded.datastorage = {getSettingsDir=function() return 'settings' end}
package.loaded.luasettings = {open=function() return {} end}
package.loaded.device = {screen={getWidth=function() return 720 end,getHeight=function() return 1024 end,
    scaleBySize=function(_,n) return n end}}
package.loaded['ui/widget/button'] = {new=function(_, b)
    assert(b.text=='Back to reading')
    return {getSize=function() return {w=100} end,paintTo=noop,free=noop}
end}
package.loaded['ui/uimanager'] = {setDirty=noop,nextTick=function(_,cb) cb() end,
    show=function(_,v) visible=v end, close=function(_,v) assert(visible==v); visible=nil end,
    isWidgetShown=function(_,v) return v==visible end}
package.loaded['ui/trapper'] = {wrap=function(_,fn) fn() end,
    dismissableRunInSubprocess=function(_,fn,_,as_string) assert(as_string); return true,fn() end}
package.loaded['ui/widget/notification'] = {notify=function(_,s) notice=s end}
package.loaded['ui/event'] = {new=function(_,name,v) assert(name=='RestoreBookLocation'); return v end}
package.loaded.CWALibraryClient={serverAddress=function(s) return s end}
local downloaded=true
package.loaded.CWALibrary={localPath=function(_,book) assert(book.uuid=='book' and book.id==7); return downloaded and '/b.epub' or nil end,
    sync=function(_,interactive,book,cb) assert(interactive and book.uuid=='book'); downloaded=true; cb() end}
local catalog=require('CWACatalog')
local visit=require('CWAAnnotationVisit')
catalog.refresh=function(_,fn) fn({books={{uuid='book',id=7,formats={{format='epub'}}}}}) end
local function open(path)
    local ui={document={file=path},view={view_modules={},registerViewModule=function(self,k,v) self.view_modules[k]=v end},
        link={},bookmark={},_ordered_touch_zones={},position=saved[path]}
    local plugin={ui=ui,settings={server='test',username='reader',password='fixture'}}
    ui.cwasync=plugin
    ui.doc_settings={readSetting=function(_,k) if k=='last_xpointer' then return saved[path] end end,
        saveSetting=function(_,k,v) if k=='last_xpointer' then saved[path]=v end end}
    function ui:saveSettings() saved[path]=self.position; visit.preserve(plugin) end
    function ui.link:getCurrentLocation() return {xpointer=ui.position} end
    ui.link.addCurrentLocationToStack=noop
    function ui.bookmark:gotoBookmark(xp) ui.position=xp end
    function ui.document:findAllText(phrase,_,_,limit) assert(phrase:find('excerpt') and limit==2); return matches end
    function ui.document:isXPointerInDocument(xp) return xp=='/citation' end
    function ui:registerTouchZones(zones) self.zone=zones[1] end
    function ui:unRegisterTouchZones() self.zone=nil end
    function ui:handleEvent(loc) self.position=loc.xpointer end
    function ui:switchDocument(file,_,cb) self:saveSettings(); visit.close(plugin); plugin.closed=true; open(file); if cb then cb(reader) end end
    reader=ui
end
local function tapSource(expected)
    local left=false
    catalog.assistantSource(reader.cwasync,{kind='passage',uuid='book',book_id=7,text='The cited excerpt',title='Book'},
        'account',function() left=true end)
    local button=visible.buttons_table[1][2]
    assert(button.text==expected); button.callback(); assert(left)
end
local function tapReturn()
    reader.view.view_modules.cwa_annotation_return:paintTo(nil,0,0)
    assert(reader.zone.handler({pos={notIntersectWith=function() return false end}}))
end
open('/b.epub'); matches={{start='/citation'}}
tapSource('Read passage'); assert(reader.position=='/citation')
reader.position='/several/pages/later'; reader:saveSettings(); assert(saved['/b.epub']=='/reading/b')
tapReturn(); assert(reader.position=='/reading/b' and not reader.zone)
open('/a.epub'); downloaded=false
tapSource('Download and read passage'); assert(reader.position=='/citation')
reader.position='/browsing'; tapReturn(); assert(reader.document.file=='/a.epub' and reader.position=='/reading/a')
assert(saved['/b.epub']=='/reading/b')
matches={{start='/one'},{start='/two'}}; tapSource('Read passage')
assert(notice:find('unambiguously') and reader.position=='/reading/a' and not reader.zone)
print('PASS citation preview, explicit download, unique lookup, temporary browsing and one-tap return')

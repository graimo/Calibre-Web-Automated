local BookList = require("ui/widget/booklist")

local Status = {}

function Status.bookInfo(book, path)
    local saved = path and BookList.getBookInfo(path) or {}
    local finished = saved.status == "complete" or book.read_status == "finished"
    local opened = finished or saved.been_opened or saved.percent_finished ~= nil
        or saved.status == "reading" or saved.status == "abandoned" or book.read_status == "in_progress"
    local info = {}
    for key, value in pairs(saved) do info[key] = value end
    info.been_opened = opened
    if opened then
        info.status = finished and "complete" or info.status or "reading"
        -- SimpleUI uses a nil percentage for New. An opened book can still be at 0%.
        info.percent_finished = finished and 1 or info.percent_finished or 0
    end
    return info
end

return Status

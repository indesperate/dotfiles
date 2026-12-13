local M = {}
local async = vim.async
local terminal, origin, client_id

local function hide()
    if terminal and terminal:valid() then
        vim.cmd.stopinsert()
        terminal:hide()
        if origin and vim.api.nvim_win_is_valid(origin) then
            vim.api.nvim_set_current_win(origin)
        end
    end
end

function M.open(files)
    if #files == 0 then
        return
    end
    hide()
    vim.cmd.edit({ args = { files[1] }, magic = { file = false } })
    for i = 2, #files do
        local buffer = vim.fn.bufadd(files[i])
        vim.bo[buffer].buflisted = true
    end
end

local function discard_exited_terminal()
    if not terminal or not terminal:buf_valid() then
        return
    end
    local channel = vim.bo[terminal.buf].channel
    if channel > 0 and vim.fn.jobwait({ channel }, 0)[1] == -1 then
        return
    end
    if terminal:buf_valid() then
        terminal:close()
    end
    terminal = nil
    client_id = nil
end

local function change_directory(id, path)
    local cmd = { "ya", "emit-to", id, "cd", "--raw", path }
    local ok, result = async.pawait(3, vim.system, cmd, { text = true })
    if ok and result.code == 0 then
        return
    end

    async.await(vim.schedule)
    local message = ok and vim.trim(result.stderr or "") or tostring(result)
    if message == "" then
        message = "exit code " .. result.code
    end
    vim.notify("Yazi cd failed: " .. message, vim.log.levels.ERROR)
end

function M.toggle(path)
    path = path and vim.fn.fnamemodify(path, ":p")
    discard_exited_terminal()
    local visible = terminal and terminal:valid()
    if visible and not path then
        hide()
        return
    end
    if not visible then
        origin = vim.api.nvim_get_current_win()
    end
    if terminal and terminal:buf_valid() then
        if path then
            async.run(change_directory, client_id, path):raise_on_error()
        end
        terminal:show():focus()
        return
    end
    local bridge = assert(vim.api.nvim_get_runtime_file("lua/local_plugins/yazi/bridge.lua", false)[1])
    local windows = vim.fn.has("win32") == 1
    local editor = windows and "yazi-nvim.cmd" or "yazi-nvim"
    local path_separator = windows and ";" or ":"
    local seconds, microseconds = vim.uv.gettimeofday()
    client_id = ("%d%06d"):format(seconds, microseconds)
    terminal = Snacks.terminal.open({ "yazi", "--client-id", client_id, path or vim.fn.getcwd() }, {
        env = {
            -- A command on PATH avoids shell-splitting executable and bridge paths in $EDITOR.
            EDITOR = editor,
            VISUAL = editor,
            PATH = vim.fs.dirname(bridge) .. path_separator .. (vim.env.PATH or ""),
            YAZI_NVIM = vim.v.progpath,
            YAZI_NVIM_BRIDGE = bridge,
            YAZI_NVIM_SERVER = vim.v.servername ~= "" and vim.v.servername or vim.fn.serverstart(),
        },
        win = {
            position = "float",
            width = 0.75,
            height = 0.75,
            border = "rounded",
            keys = {
                term_normal = false,
                hide_yazi = { "<C-q>", hide, mode = "t", desc = "Hide Yazi" },
            },
        },
    })
end

local function open_if_directory(buf, path)
    local _, stat = async.await(2, vim.uv.fs_stat, path)
    if not stat or stat.type ~= "directory" then
        return
    end

    async.await(vim.schedule)
    if vim.api.nvim_get_current_buf() ~= buf or vim.api.nvim_buf_get_name(buf) ~= path or vim.bo[buf].modified then
        return
    end
    vim.cmd.enew()
    vim.api.nvim_buf_delete(buf, {})
    M.toggle(path)
end

function M.setup()
    vim.g.loaded_nvim_dir_plugin = 1
    vim.g.loaded_netrwPlugin = 1
    vim.api.nvim_create_autocmd("BufEnter", {
        group = vim.api.nvim_create_augroup("YaziDirectories", { clear = true }),
        callback = function(event)
            local path = vim.api.nvim_buf_get_name(event.buf)
            if path ~= "" and vim.bo[event.buf].buftype == "" then
                async.run(open_if_directory, event.buf, path):raise_on_error()
            end
        end,
    })
end

return M

local map = vim.keymap.set

-- window navigation
map("n", "<C-h>", "<C-w>h", { desc = "Move to left window" })
map("n", "<C-j>", "<C-w>j", { desc = "Move to below window" })
map("n", "<C-k>", "<C-w>k", { desc = "Move to above window" })
map("n", "<C-l>", "<C-w>l", { desc = "Move to right window" })

map("n", "<Esc>", function()
    vim.cmd.nohlsearch()
    vim.api.nvim_buf_clear_namespace(0, vim.api.nvim_create_namespace("nvim.multicursor"), 0, -1)
end, { desc = "Clear search highlight and multicursors" })

-- useful map
map("n", "H", "<cmd>bprevious<cr>", { desc = "Prev buffer" })
map("n", "L", "<cmd>bnext<cr>", { desc = "Next buffer" })
map("n", "gb", "<cmd>BufferLinePick<cr>", { desc = "Pick buffer", silent = true })

-- lsp map
map("n", "<leader>r", vim.lsp.buf.rename, { desc = "Lsp rename", silent = true })
map("n", "<leader>a", vim.lsp.buf.code_action, { desc = "Lsp action", silent = true })
map("n", "gd", vim.lsp.buf.definition, { desc = "Lsp def", silent = true })
map("n", "gi", vim.lsp.buf.implementation, { desc = "Lsp impl", silent = true })
map("n", "J", vim.diagnostic.open_float, { desc = "Open diagnostic", silent = true })

map("x", "J", ":m '>+1<cr>gv=gv", { desc = "move down", silent = true })
map("x", "K", ":m '<-2<cr>gv=gv", { desc = "move up", silent = true })

map("x", "<c-c>", '"+y', { desc = "Copy to clipboard", silent = true })

-- better indenting
map("x", "<", "<gv")
map("x", ">", ">gv")

-- visual normal
map("x", ".", ":norm.<cr>", { desc = "Visual normal" })

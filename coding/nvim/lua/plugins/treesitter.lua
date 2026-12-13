return {
    {
        "nvim-treesitter/nvim-treesitter",
        build = ":TSUpdate",
        branch = "main",
        config = function()
            local treesitter = require("nvim-treesitter")
            treesitter.setup({})
            local should_install = {
                "bash",
                "c",
                "cpp",
                "cmake",
                "csv",
                "javascript",
                "just",
                "json",
                "lua",
                "markdown",
                "markdown_inline",
                "make",
                "nu",
                "python",
                "rust",
                "toml",
                "tsx",
                "typescript",
                "vim",
                "vimdoc",
                "yaml",
                "zig",
            }

            treesitter.install(should_install)

            vim.api.nvim_create_autocmd("FileType", {
                callback = function(args)
                    local lang = vim.treesitter.language.get_lang(args.match)
                    if lang and vim.treesitter.language.add(lang) then
                        vim.treesitter.start(args.buf, lang)
                    end
                end,
            })
        end,
    },
}

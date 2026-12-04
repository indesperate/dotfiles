return {
    {
        "nvim-mini/mini.pairs",
        event = "InsertEnter",
        config = true,
    },
    {
        "kylechui/nvim-surround",
        event = "VeryLazy",
        config = function()
            require("nvim-surround").setup({})
        end,
    },
}

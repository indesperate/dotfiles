-- The first character of package.config is the server's directory separator.
local is_windows = package.config:sub(1, 1) == "\\"

-- Tabs
rex.bind("ctrl+a>c", "client.tab.new")
rex.bind("ctrl+a>n", "client.tab.next")
rex.bind("ctrl+a>p", "client.tab.previous")
rex.bind("ctrl+a>shift+x", "client.tab.close")
rex.bind("ctrl+a>r", "client.tab.rename")
rex.bind("ctrl+a>w", "client.tab.switch")

local go_to_tab = "client.tab.goto"

if is_windows then
  rex.unbind("ctrl+shift+f", "client.tab.switch")
end

for index = 1, 8 do
  rex.bind("alt+" .. index, go_to_tab, { index = index })
end

rex.bind("alt+9", go_to_tab, { index = -1 })

-- Splits
if is_windows then
  rex.unbind("ctrl+d", "pane.split.right")
end
rex.bind("ctrl+a>-", "pane.split", { direction = "down" })
rex.bind("ctrl+a>shift+\\", "pane.split", { direction = "right" })
rex.bind("ctrl+a>h", "pane.focus", { direction = "left" })
rex.bind("ctrl+a>j", "pane.focus", { direction = "down" })
rex.bind("ctrl+a>k", "pane.focus", { direction = "up" })
rex.bind("ctrl+a>l", "pane.focus", { direction = "right" })
rex.bind("ctrl+[", "pane.focus_previous")
rex.bind("ctrl+]", "pane.focus_next")
rex.bind("ctrl+a>z", "pane.zoom")
rex.bind("ctrl+a>x", "pane.close")

-- Scrollback and key forwarding
rex.bind("ctrl+a>[", "pane.copy_mode.enter")
rex.bind("ctrl+a>ctrl+a", "pane.send_key", { key = "ctrl+a" })

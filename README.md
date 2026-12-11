# Claude + LibreOffice

Two ways to use Claude with LibreOffice on Linux:

1. **An extension inside LibreOffice.** Adds a *Claude* menu, an **Ask Claude**
   command (Ctrl+Alt+J), a **chat window** (Ctrl+Alt+Space) and a **chat panel**
   in the sidebar (Ctrl+Shift+Alt+J). It uses your existing Claude Code login (`claude`), so
   you don't need an API key.
2. **An MCP server.** Gives Claude (Claude Code, Claude Desktop, any MCP client)
   tools to read, create, edit, convert and render LibreOffice and Office files,
   and to work with the document you have open.

Each works without the other. Together, the chat panel's **"Let Claude edit the
document"** option lets Claude change the open document directly.

> Unofficial community project. Not affiliated with or endorsed by Anthropic or
> The Document Foundation.

## Requirements

- Linux with LibreOffice 7.x or newer (tested with 26.8), including its Python
  scripting support (`uno` importable from the system Python)
- [Claude Code](https://claude.com/claude-code), installed and logged in (`claude`)
- [`uv`](https://docs.astral.sh/uv/), only for the MCP server
- `zip`, only to build the extension

## Install

```sh
git clone https://github.com/meivenn/libreoffice-claude.git
cd libreoffice-claude
```

## 1. The extension

```sh
./build-extension.sh
unopkg add --force -s dist/claude-libreoffice.oxt  # -s: skip the MIT license prompt; then restart LibreOffice
```

Or download `claude-libreoffice-<version>.oxt` from the
[releases page](https://github.com/meivenn/libreoffice-claude/releases) and
`unopkg add --force -s` it. A release build doesn't know where you cloned the repo:
it looks for the MCP server at `~/libreoffice-mcp/run.sh`, so clone there or set
`"mcp_server"` in `~/.config/claude-libreoffice/config.json`.

Maintainers: push a tag such as `v0.2.0` and the Release workflow builds the
`.oxt` (with that version) and publishes it.

### Ask Claude (Ctrl+Alt+J or Claude ▸ Ask Claude…)

Select some text (or cells, or a text box on a slide), press **Ctrl+Alt+J**, and
type or pick an instruction such as *Fix spelling and grammar*, *Make it
shorter* or *Translate to English*. Then choose what happens to the answer:

- **Replace the selection**
- **Insert after the selection**
- **Just show me the answer** (with Insert, Replace and Copy buttons)

With nothing selected, it can write at the cursor (Writer) or into the selected
cell (Calc). Each change is a single Undo step. Answers take a few seconds;
LibreOffice stays usable while you wait.

### Chat window (Ctrl+Alt+Space or Claude ▸ Open Claude Chat Window)

A separate window with a full chat interface: answers stream in as they're
written, Markdown is rendered, and each answer has a **Copy** button. It works
on whichever document you used last; the header shows which one and what's
selected. **Enter** sends, **Shift+Enter** adds a new line. The Selection /
Whole doc toggles choose what Claude gets to see with your message.

Claude makes changes in the document itself. The mode menu under the message
box (or **Shift+Tab**) sets what it may do:

- **Ask before edits** (default): Claude can read the document freely, but
  every change shows up as a card with what it wants to do (for example the new
  text) and **Allow**, **Always allow …** (for the rest of this chat) and
  **Deny**. Denied changes don't happen, and Claude asks what you want instead.
- **Edit automatically**: Claude changes the document without asking. Each
  change can still be undone with Ctrl+Z.
- **Chat only**: Claude can't change anything; it only answers in the window.

Set the starting mode with `"edit_mode": "ask" | "auto" | "chat"` in the
`"window"` settings below.

It's a small GTK window around WebKitGTK (`webkit2gtk-4.1` and
`python-gobject`). Without those it opens in Chrome or Chromium app mode, or
your browser. Behind it is a web server inside LibreOffice that listens only on
127.0.0.1, on a random port, and requires a random key that changes each time
LibreOffice starts.

### Chat panel (Ctrl+Shift+Alt+J or the speech-bubble tab in the sidebar)

A conversation that remembers what you said earlier (per document window),
with the same edit modes as the chat window. The **Selection** and **Whole doc**
pills choose what Claude sees with your message.

Claude changes the document itself ("fix the grammar of my selection", "give
the deck a darker background"). The menu next to **Send** sets what it may do:

- **Ask before edits** (default): each change appears as a card above the
  message box, with what Claude wants to do and a preview, and **Allow**,
  **Always allow** (for the rest of this chat) and **Deny**. The conversation
  notes what you allowed.
- **Edit automatically**: Claude changes the document without asking.
- **Chat only**: Claude only answers.

Editing needs the MCP server below; LibreOffice opens its local control port
for it automatically. **Ctrl+Enter** sends, and while Claude is working the
Send button becomes **Stop**. **Copy answer** copies Claude's last reply.

### Settings

Optional: `~/.config/claude-libreoffice/config.json`

```json
{
  "claude": "/path/to/claude",
  "model": "claude-sonnet-5-5",
  "mcp_server": "/path/to/libreoffice-claude/run.sh",
  "live_port": 2002,
  "timeout": 600,
  "max_doc_chars": 80000
}
```

Personal look for the chat window: add a `"window"` section. It stays on your
machine, so you can use your own logo and colours:

```json
{
  "window": {
    "name": "Claude",
    "edit_mode": "ask",
    "logo": "~/Pictures/my-logo.svg",
    "logo_thinking": "~/Pictures/my-logo-animated.gif",
    "thinking_animation": "pulse",
    "theme": "auto",
    "font": "Inter, sans-serif",
    "response_font": "Georgia, serif",
    "greeting": "What are we working on?",
    "colors": { "accent": "#c96442", "bg": "#faf9f5" },
    "colors_dark": { "accent": "#d97757", "bg": "#262624" }
  }
}
```

Colour names: `bg`, `surface`, `surface-2`, `border`, `text`, `muted`,
`accent`, `accent-text`, `user-bubble`, `code-bg`. `theme` is `auto`, `light`
or `dark`. While Claude is thinking or writing, the reply's avatar shows
`logo_thinking` (any image, including an animated GIF, WebP, APNG or SVG) with
`thinking_animation` applied: `pulse`, `spin` or `none`. Without `logo_thinking`
it shows your `logo` with a pulse, or, if you set neither, the built-in animated
speech bubble. Use `none` if your thinking logo is already animated.
Reopen the window to apply changes.

All keys are optional. `model` picks a faster or cheaper model; the default is
Claude Code's default. `mcp_server` defaults to `run.sh` in the folder you built
the extension from. Errors are logged to `~/.cache/claude-libreoffice/log.txt`.

### Privacy

The extension sends text to Claude only when you send a message or use Ask Claude: your
instruction, plus your selection and/or the whole document if those options are
on. It runs `claude -p` with no built-in tools (no shell, no file access). With
"Let Claude edit the document" on, Claude also gets the LibreOffice MCP tools.

## 2. The MCP server

```sh
claude mcp add --scope user libreoffice -- "$PWD/run.sh"     # from the repo folder
```

`run.sh` creates `.venv` on first
start, with system site-packages so it can import `uno`. Start a new Claude
session afterwards.

| Group | Tools |
|---|---|
| Any document | `read_document`, `convert`, `create_document`, `find_replace` |
| Slides | `list_slides`, `edit_slide` (title, body, speaker notes), `add_slide`, `delete_slide`, `move_slide`, `duplicate_slide`, `export_slide_images` |
| Presentation design | `get_presentation_info`, `set_background`, `set_layout`, `set_transition`, `set_slide_size`, `format_all_text` |
| Shapes on a slide | `list_shapes`, `add_shape`, `edit_shape`, `delete_shape`, `format_text` |
| Spreadsheets | `read_sheet`, `write_cells` |
| Open window | `get_active_document`, `read_active_document`, `get_selection`, `insert_text`, `save_active`, `open_file` |

### Presentation design

The design tools change everything about an Impress or PowerPoint deck, not just
its text. They work on .odp and .pptx (and Draw pages, where it makes sense):

- **Backgrounds** (`set_background`): solid colour, gradient or picture, per
  slide (`slides=[1, 3]` or `"all"`) or per master page; `use_master` goes back to
  the master's background.
- **Layouts and master pages** (`set_layout`, `get_presentation_info`): layouts
  such as `title`, `title_content`, `two_content`, `title_only`, `blank`,
  `centered_text`, `four_content`. In PowerPoint files each PowerPoint layout
  becomes a master page, so you pick it with `master=`.
- **Shapes** (`list_shapes`, `add_shape`, `edit_shape`, `delete_shape`): text
  boxes, rectangles, ellipses, triangles, arrows, stars, lines and pictures, on a
  slide or on a master page (for a logo on every slide). Move, resize, rotate,
  fill (colour, gradient, picture, transparency), outline, shadow and stacking
  order.
- **Text** (`format_text`): font, size, bold/italic/underline, colour, alignment,
  bullets or numbering, indent level, line spacing, and vertical alignment, for a
  whole shape, some paragraphs, or every occurrence of a word.
- **Deck-wide styling** (`format_all_text`): "make every title dark blue" changes
  the master text styles and the matching text on every slide.
- **Transitions, hidden slides, timing** (`set_transition`), **slide size**
  (`set_slide_size`: 16:9, 4:3, A4 … with the content scaled to fit), and
  **speaker notes** (`edit_slide`).

Lengths are in cm, or strings such as `"25%"` (of the slide), `"30mm"` or `"2in"`.
Colours are `#1f3a93`, `rgb(31, 58, 147)` or names such as `dark blue`. Rotation
is in degrees clockwise. Shapes are numbered back to front, as `list_shapes`
shows them; you can also use their name, or `title` / `body`.

All slide and design tools take an optional `path`. Leave it out to work on the
presentation that's active in your LibreOffice window (needs `lo-live`), even if
it was never saved. With `slide` left out as well, shape tools use the slide
you're looking at. In the chat window's "Ask before edits" mode, each design
change shows a card such as *Change the background of slide 3*, with the colour
swatches or the picture.

File tools run in a hidden headless LibreOffice with its own profile in
`~/.cache/libreoffice-mcp`, so they work whether or not LibreOffice is open. If
the file is open in your LibreOffice window, they edit that open copy instead:
you see the change, and it's left unsaved for you to save. A file open in a
LibreOffice that isn't reachable is opened read-only, and edits are refused.

### Open-window tools

These need LibreOffice listening on 127.0.0.1:2002. Run:

```sh
./lo-live            # also works while LibreOffice is already open
```

The chat panel's edit mode does this for you. While the port is open, any
program running as your user can control LibreOffice through it; it isn't
reachable from other machines.

Env vars: `LO_MCP_LIVE_PORT` (2002), `LO_MCP_WORKER_PORT` (2003), `LO_MCP_CACHE`.

## Tests

```sh
.venv/bin/python tests/smoke.py /tmp/lo-mcp-test        # MCP server tools, incl. design tools on .pptx/.odp
.venv/bin/python tests/ext_test.py /tmp/lo-ext-profile  # extension (add --no-claude to skip live Claude calls)
.venv/bin/python tests/chat_test.py /tmp/lo-chat-profile # chat window server (--serve keeps it running to try the page)
```

Each starts its own LibreOffice with a throwaway profile on its own ports
(the smoke test uses 2013 and 2014), so they don't touch the LibreOffice you
have open. The smoke test needs Pillow (`python-pillow`) to make a test picture.

## License

MIT



[![M8ven Verified](https://m8ven.ai/badge/mcp/meivenn-libreoffice-claude-jyzn22?variant=verified&v=d232e0503cb7bbe8eb2147e4f5891b81)](https://m8ven.ai/mcp/meivenn-libreoffice-claude-jyzn22?s=readme)
# Provider icons

The card header icons (design §6). Each mark is the trademark of its vendor and is used
only to identify that vendor's product on its card. Headroom is not affiliated with or
endorsed by Anthropic, OpenAI or Google.

All files were retrieved on 2026-12-04 and reduced to shapes only: no scripts, `<style>`
blocks, external references, embedded images or metadata (`antigravity.svg` keeps one
inline `mask-type` style attribute on its mask). Colours are the vendors' own.

| File | Card(s) | Mark | Source | Changes |
|---|---|---|---|---|
| `claude.svg` | Claude Code | Claude (Anthropic), `#D97757` | Simple Icons 16.39.0, `icons/claude.svg`: https://cdn.jsdelivr.net/npm/simple-icons@16.39.0/icons/claude.svg (Simple Icons cites https://claude.ai) | Removed `<title>` and `role`; set the brand colour Simple Icons lists for it. |
| `openai.svg` | Codex | OpenAI "Blossom" mark, black | OpenAI brand page https://openai.com/brand/, file `Blossom_Light.svg`: https://images.ctfassets.net/kftzwdyauwt9/3hUGLn3ypllZ0oa01qOYVq/28e8188e6f11b84c3e876569d492734f/Blossom_Light.svg | Kept only the mark's path; dropped the construction grid and the second (large) copy; square viewBox around the mark. No Codex-specific mark was found published as SVG on openai.com, developers.openai.com or chatgpt.com/codex, so the OpenAI mark is used. |
| `antigravity.svg` | Antigravity · Gemini, Antigravity · Claude / GPT | Google Antigravity mark, full colour | Antigravity site favicon: https://antigravity.google/favicon.svg | Removed the `<style>` block and the background circle; renamed internal ids; cropped the viewBox to the mark. The blur filters and mask that draw the gradient are kept. |

The OpenAI mark is black on transparent, so every icon sits on a light tile in both themes
(`.tile` in `styles.css`) rather than being recoloured.

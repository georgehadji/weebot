---
status: reference
date: 2026-12-29
---

# Model routing against current scores and prices (2026-12-29)

Follows [model_routing_2026_11_03.md](model_routing_2026_11_03.md). Sources, all read 2026-12-29: the OpenRouter model list (491 text models, 481 after filtering), per-endpoint prices and data policies from OpenRouter, and Artificial Analysis (AA) scores and arenas. No billed Weebot run was made, so nothing below is measured on Weebot's own tasks unless it says so.

## Method

Weebot sends plain ids, so each model runs at its provider's **default** reasoning effort. Scores are read at that effort, not at the model's best one. Haiku 5.5 is the clearest case: index 34 at max effort, 22 at the medium it runs at.

Columns: AA Intelligence Index, cost per AA task, AutomationBench (AB), Terminal-Bench 4.1 (TB), FrontierCode (FC), Omniscience (Om, higher means fewer made-up facts), Briefcase (BC, knowledge work Elo), time to first answer.

| Model (default effort) | Index | $/task | AB | TB | FC | Om | BC | First answer |
|---|---|---|---|---|---|---|---|---|
| GPT-6.2 Sol (medium) | 48 | 0.47 | 65 | 56 | 41 | 34 | 1490 | 2.6 s |
| Kimi K3.2 Flash (max) | 44 | 1.64 | 76 | 59 | 30 | 16 | 1746 | 36.7 s |
| DeepSeek V4.1 Flash 1214 (high) | 37 | 0.06-0.25 (a) | 74 | 55 | 27 | 1 | 1620 | 19 s |
| Muse Ember 1.1 (max) | 37 | 0.09 | 61 | 54 | 30 | 7 | 1568 | 12.6 s |
| Mistral 5 Flash (max) | 37 | 0.39 (b) | 79 | 44 | 25 | 8 | 1672 | 44.8 s |
| GPT-6.1 Terra (medium) | 34 | 0.20 | 57 | 32 | 35 | 27 | 1192 | 4.9 s |
| MiMo-V2.6-Pro | 27 | 0.32 | 56 | 35 | 24 | -5 | 1508 | 103 s |
| Haiku 5.5 (medium) | 22 | 0.46 | 28 | 15 | 16 | 4 | 1360 | 12 s |
| GPT-6 Luna (medium) | 16 | 0.05 | 35 | 3 | 13 | -14 | 1095 | 5.9 s |

(a) AA charges DeepSeek's own list price ($1.14). The range is that figure scaled to the OpenRouter hosts' prices.
(b) Scaled to OpenRouter's 50% discount; $0.97 at list price.

MiniMax-M3.1-Flash, MiMo-V2.6-Flash, Qwen3.8-Flash, Gemini 3.8 Flash and GPT-5.6 Luna were not found with a current AA index. They leave the role table; the first three stay as last resorts in `MODEL_FALLBACK_OPENROUTER_CHAIN`.

## Applied: text

| Role or tier | Before | After | Why |
|---|---|---|---|
| Tier 1 (executor) | DeepSeek -1017 | DeepSeek -1214 | same line as the user's pick, newer snapshot |
| Tier 2, sub-agent "budget" | MiniMax M3.1 Flash | Muse Ember 1.1 | index equal to tier 1 at $0.09, three hosts |
| Tier 3, sub-agent "standard" | MiMo-V2.6-Pro | GPT-6.1 Terra | 34 vs 27, cheaper, 4.9 s vs 103 s |
| Tier 4 | GPT-6.1 Sol | GPT-6.2 Sol | same price, newer |
| `MODEL_BUDGET` | GPT-6 Luna | Muse Ember 1.1 | 37 vs 16, lower token price; $0.09 vs $0.05 per task because it reasons more |
| planner | Haiku, Sol, Kimi Pro | Haiku, Sol, Kimi Flash | Kimi Pro is one point lower at $4.55 |
| coder, critic, analyst, reviewer | Kimi Pro as a fallback | Kimi Flash | same |
| executor, admin, automation, verifier | MiniMax or MiMo Flash as fallback | Muse Ember (automation also Kimi) | scored, cheap |
| researcher | Haiku, Sol, DeepSeek | Haiku, Sol, Kimi | Om 16 vs 1 |
| product_manager | MiMo-Pro, Sonnet, Sol | DeepSeek, Kimi, Sonnet | BC 1620 and 1746 vs 1508 |
| designer | MiMo-Pro, Sonnet, DeepSeek | DeepSeek, Sonnet, Kimi | Design Arena: websites 1362 for all three, web apps 1299 vs 1281 (Sonnet) and 1241 (MiMo) |
| documentation, summarizer | Haiku, MiMo Flash, Qwen Flash | Muse Ember, DeepSeek, Haiku | 37 at $0.09 vs 22 at $0.46; BC 1568 vs 1360 |
| subagent | Luna, MiMo Flash, Haiku | Muse Ember, DeepSeek, Haiku | 37 vs 16 |
| vision | GPT-5.6 Luna, Haiku, Gemini 3.8, MiMo | Terra, Kimi, Muse Ember, Haiku | MMMU-Pro: Terra 83, Kimi 83; no score found for the models they replace. Terra costs about 5x more per token than GPT-5.6 Luna |
| task `long_context` | MiMo-Pro, DeepSeek | DeepSeek, Sol | long-context test 32 and 32 vs 13 (DeepSeek's figure is at max effort) |
| MoA references | MiMo-Pro, DeepSeek, MiniMax, Haiku | Terra, DeepSeek, Muse Ember, Haiku | four labs; the first also writes the final answer |
| `MODEL_FACTORY_OPENAI` | gpt-5.4-mini | gpt-6.1-terra | similar price, current generation |

`PREMIUM_MODELS` loses Kimi: Flash costs $0.30/$1.20 per million tokens. `MODEL_FALLBACK_NON_OPENROUTER` stays on GPT-6 Luna, because those clients cannot call a Meta model.

## Considered and not used

- **Mistral 5 Flash.** Best AB score, but OpenRouter's cheapest host for it ("Mistral Contributor") keeps prompts and trains on them, and Weebot sends no `data_collection` preference.
- **Opus 5.6 and Sonnet 5.6.** Same price as 5.5 and stronger, but the user's rule of 2026-10-23 allows only Claude 5.5.
- **GLM-5.4, Qwen4 Max, MiniMax M4, Gemini Helium.** Each costs more per task than Sol 6.2 and scores lower.

## Applied: images and video

Ranked on AA's text-to-image and text-to-video arenas against price.

| Use | First choice | Evidence |
|---|---|---|
| hero, photo, diagram, general | `google/gemini-nano-banana-3` | Elo 1214 at $0.034; only GPT Image 2.5 and 2.6 match or beat it, at $0.21 |
| social | `meta/muse-image-2` | Elo 1186 at $0.01 |
| icon | `recraft/recraft-v4.1-vector` | vector output, $0.08 against $0.30 for Pro Vector |
| logo, text, brand | `ideogram/ideogram-v3-turbo` (direct key), then the above | unchanged first choice, not re-scored |
| all video | `meta/muse-video-2` | Elo 1262 at $4.80 a minute; the only higher one, Kling 4.5 Preview, is not on OpenRouter |

Five routed ids no longer existed on OpenRouter: `openai/sora-2-pro` (first for cinematic), `alibaba/wan-2.7` (first for product), `alibaba/wan-2.6`, `bytedance/seedance-1-5-pro`, `microsoft/mai-image-2.5`. The `MODEL_IMAGE_*` and `MODEL_VIDEO_*` constants and five `get_*` / `describe_*` helpers had no caller and are gone.

## Found and not fixed

1. **The media tools call the wrong OpenRouter endpoint.** `VideoGenTool` and `ImageGenTool` post to `/chat/completions`. OpenRouter's docs say video needs `POST /api/v1/videos` (a job to poll) and image-only models need `POST /api/v1/images`. Of the image models routed before this change, only Gemini 2.5 Flash Image is listed for chat completions; of the videos, none. After it, Nano Banana 3 is, so images work without a direct key; OpenRouter video does not work until the tool calls `/api/v1/videos`. Gemini Omni 1.2 Flash does answer on chat completions, but it is not routed: whether the tool can read its answer is unchecked, and an unread answer is still billed (about $0.84). All of this is read from the model list and docs, not from a live call.
2. **DeepSeek direct runs without thinking.** With `DEEPSEEK_API_KEY` set, that API is tried first, with thinking off unless a caller asks for effort. AA scores that mode 25, not 37, and at a higher price than the OpenRouter hosts. DeepSeek's own endpoint also trains on prompts.
3. **Nothing tests media ids against a live list**, which is how the five dead ones stayed.

## Needs a billed eval before switching

**Haiku first for planner, researcher and reviewer.** Weebot's own billed eval of 2026-10-23 had Haiku tied with the stronger models at 3x to 18x lower cost, so these stay. Public scores disagree: at the same cost per AA task, Sol 6.2 scores 48 against 22, and 34 against 4 on factuality. The researcher role carries the most risk, because that eval did not test made-up facts.

"""Frozen Node-parity pricing defaults, packaged with the Python backend."""
DEFAULT_PRICING = [{'model': 'OmniHuman 2.0', 'unitCostCents': 0, 'unit': 'per_second',
 'notes': 'UNPRICED - configure the account rate before enabling. Zero is unknown, not free. Billed by audio length; no resolution multiplier.'},
 {'model': 'Seedream 5.0 Pro',
  'unitCostCents': 4500,
  'unit': 'per_1000_images',
  'notes': 'Estimated published rate: outputs up to 2.61 megapixels; not invoice reconciled.'},
 {'model': 'Seedream 5.0 Pro · large',
  'unitCostCents': 9000,
  'unit': 'per_1000_images',
  'notes': 'Estimated published rate: outputs above 2.61 megapixels.'},
 {'model': 'Seedream 5.0 Pro · extra reference',
  'unitCostCents': 300,
  'unit': 'per_1000_images',
  'notes': 'Estimated surcharge for each reference after the first.'},
 {'model': 'Seedream 5.5',
  'unitCostCents': 2000,
  'unit': 'per_1000_images',
  'notes': 'BytePlus ModelArk published rate (2026-11-14): $0.02 per output image up to 2.61 megapixels; not invoice reconciled.'},
 {'model': 'Seedream 5.5 · input image',
  'unitCostCents': 800,
  'unit': 'per_1000_images',
  'notes': 'BytePlus ModelArk published rate (2026-11-14): $0.008 per input image; applies to every reference.'},
 {'model': 'Nano Banana 2',
  'unitCostCents': 5,
  'unit': 'per_image',
  'notes': 'Gemini 3.1 Flash Image (direct API); base = 1K, scaled by resolution factor'},
 {'model': 'Nano Banana Pro',
  'unitCostCents': 14,
  'unit': 'per_image',
  'notes': 'Gemini 3 Pro Image; base = 1K, scaled by resolution factor'},
 {'model': 'Nano Banana 2.1',
  'unitCostCents': 4,
  'unit': 'per_image',
  'notes': 'Gemini Nano Banana 2.1; base = 1K, scaled by resolution factor. Published image output (2026-10): '
           '$0.0336 1K, $0.0504 2K, $0.113 4K per image, rounded up to whole cents; thinking and input tokens '
           'not included'},
 {'model': 'Seedance 2.0',
  'unitCostCents': 8,
  'unit': 'per_second',
  'notes': 'BytePlus Seedance standard — base rate at 720p; 480p/1080p scale by '
           'VIDEO_RESOLUTION_FACTOR'},
 {'model': 'Seedance 2.0 Mini',
  'unitCostCents': 3,
  'unit': 'per_second',
  'notes': 'BytePlus Seedance fast/mini — base rate at 720p; 480p scales by VIDEO_RESOLUTION_FACTOR'},
 {'model': 'Seedance 2.0 · audio',
  'unitCostCents': 2,
  'unit': 'per_second',
  'notes': 'PLACEHOLDER — audio surcharge added on top of Seedance 2.0; not yet verified against an '
           'invoice'},
 {'model': 'Seedance 2.0 Mini · audio',
  'unitCostCents': 1,
  'unit': 'per_second',
  'notes': 'PLACEHOLDER — audio surcharge added on top of Seedance 2.0 Mini; not yet verified against '
           'an invoice'},
 {'model': 'Seedance 2.5',
  'unitCostCents': 8,
  'unit': 'per_second',
  'notes': "PLACEHOLDER enqueue-time estimate only, same rough shape as Seedance 2.0's rate — "
           'overwritten by the exact token-based cost (see the per-token rows below) the moment the '
           'task succeeds.'},
 {'model': 'Seedance 2.5 · 4k per-token', 'unitCostCents': 470, 'unit': 'per_million_tokens',
  'notes': 'BytePlus ModelArk 2026-11-28: 4K without video input, $4.70 per million tokens.'},
 {'model': 'Seedance 2.5 · 4k per-token (video input)', 'unitCostCents': 290, 'unit': 'per_million_tokens',
  'notes': 'BytePlus ModelArk 2026-11-28: 4K with video input, $2.90 per million tokens. Minimum floors unverified.'},
 {'model': 'Seedance 2.5 · per-token',
  'unitCostCents': 1070,
  'unit': 'per_million_tokens',
  'notes': 'Official BytePlus rate, no video input (text-to-video / image-to-video / reference-to-video '
           'with no attached clip): $10.70 per 1M tokens.'},
 {'model': 'Seedance 2.5 · per-token (video input)',
  'unitCostCents': 640,
  'unit': 'per_million_tokens',
  'notes': 'Official BytePlus rate when a reference clip is attached (video-to-video, Edit, Extend): '
           '$6.40 per 1M tokens, cheaper than the no-video-input rate.'},
 {'model': 'Kling Image 3.0',
  'unitCostCents': 3,
  'unit': 'per_image',
  'notes': 'kling-v3 — vendor list price 8 units ($0.028)/image at 1K and 2K alike; 3¢ is $0.028 '
           'rounded up to whole cents'},
 {'model': 'Kling Image 2.1',
  'unitCostCents': 1,
  'unit': 'per_image',
  'notes': 'kling-v2-1 text-to-image — vendor list price 4 units ($0.014)/image at 1K and 2K alike; see '
           "the '· image-to-image' row for reference-image jobs"},
 {'model': 'Kling Image 2.1 · image-to-image',
  'unitCostCents': 3,
  'unit': 'per_image',
  'notes': 'kling-v2-1 with a reference image — vendor list price 8 units ($0.028)/image, double the '
           'text-to-image rate'},
 {'model': 'GPT Image 2.5 Sunburst',
  'unitCostCents': 21,
  'unit': 'per_image',
  'notes': 'PLACEHOLDER enqueue-time estimate only, base = 1024x1024 high quality, scaled by the exact size sent '
           '(its pixels over 1024x1024, e.g. 2880x2880 x7.91) and by quality (low x0.03, medium x0.25, high x1, xhigh x2, '
           'max x4). OpenAI publishes no per-image price for '
           'gpt-image-2.5-sunburst (2026-11-04); 21 cents is GPT Image 2 high quality at 1024x1024, and the low/medium '
           'factors are GPT Image 2 low ($0.006) and medium ($0.053) over high ($0.211). xhigh and max have no published '
           'figure; doubling per tier is an assumption that keeps admission from underpricing them. Replaced by the exact '
           'token cost (the three per-token rows below) when the image succeeds.'},
 {'model': 'GPT Image 2.5 Sunburst · text input',
  'unitCostCents': 500,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.5-sunburst text input tokens (the prompt): $5.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-04).'},
 {'model': 'GPT Image 2.5 Sunburst · image input',
  'unitCostCents': 800,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.5-sunburst image input tokens (reference images): $8.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-04).'},
 {'model': 'GPT Image 2.5 Sunburst · image output',
  'unitCostCents': 3000,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.5-sunburst image output tokens: $30.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-04). Text output is not billed.'},
 {'model': 'GPT Image 2.5 Flare',
  'unitCostCents': 21,
  'unit': 'per_image',
  'notes': 'PLACEHOLDER enqueue-time estimate only, base = 1024x1024 high quality, scaled by the exact size sent '
           '(its pixels over 1024x1024, e.g. 2880x2880 x7.91) and by quality (low x0.03, medium x0.25, high x1, xhigh x2, '
           'max x4). OpenAI publishes no per-image price for '
           'gpt-image-2.5-flare (2026-11-04); 21 cents is GPT Image 2 high quality at 1024x1024, and the low/medium '
           'factors are GPT Image 2 low ($0.006) and medium ($0.053) over high ($0.211). xhigh and max have no published '
           'figure; doubling per tier is an assumption that keeps admission from underpricing them. Replaced by the exact '
           'token cost (the three per-token rows below) when the image succeeds.'},
 {'model': 'GPT Image 2.5 Flare · text input',
  'unitCostCents': 500,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.5-flare text input tokens (the prompt): $5.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-04).'},
 {'model': 'GPT Image 2.5 Flare · image input',
  'unitCostCents': 800,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.5-flare image input tokens (reference images): $8.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-04).'},
 {'model': 'GPT Image 2.5 Flare · image output',
  'unitCostCents': 3000,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.5-flare image output tokens: $30.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-04). Text output is not billed.'},
 {'model': 'GPT Image 2.6 Sunburst',
  'unitCostCents': 21,
  'unit': 'per_image',
  'notes': 'PLACEHOLDER enqueue-time estimate only, base = 1024x1024 high quality, scaled by the exact size sent '
           '(its pixels over 1024x1024, e.g. 2880x2880 x7.91) and by quality (low x0.03, medium x0.25, high x1, xhigh x2, '
           'max x4). OpenAI publishes no per-image price for '
           'gpt-image-2.6-sunburst (2026-11-12); 21 cents is GPT Image 2 high quality at 1024x1024, and the low/medium '
           'factors are GPT Image 2 low ($0.006) and medium ($0.053) over high ($0.211). xhigh and max have no published '
           'figure; doubling per tier is an assumption that keeps admission from underpricing them. Replaced by the exact '
           'token cost (the three per-token rows below) when the image succeeds.'},
 {'model': 'GPT Image 2.6 Sunburst · text input',
  'unitCostCents': 500,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.6-sunburst text input tokens (the prompt): $5.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-12).'},
 {'model': 'GPT Image 2.6 Sunburst · image input',
  'unitCostCents': 800,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.6-sunburst image input tokens (reference images): $8.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-12).'},
 {'model': 'GPT Image 2.6 Sunburst · image output',
  'unitCostCents': 3000,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.6-sunburst image output tokens: $30.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-12). Text output is not billed.'},
 {'model': 'GPT Image 2.6 Flare',
  'unitCostCents': 21,
  'unit': 'per_image',
  'notes': 'PLACEHOLDER enqueue-time estimate only, base = 1024x1024 high quality, scaled by the exact size sent '
           '(its pixels over 1024x1024, e.g. 2880x2880 x7.91) and by quality (low x0.03, medium x0.25, high x1, xhigh x2, '
           'max x4). OpenAI publishes no per-image price for '
           'gpt-image-2.6-flare (2026-11-12); 21 cents is GPT Image 2 high quality at 1024x1024, and the low/medium '
           'factors are GPT Image 2 low ($0.006) and medium ($0.053) over high ($0.211). xhigh and max have no published '
           'figure; doubling per tier is an assumption that keeps admission from underpricing them. Replaced by the exact '
           'token cost (the three per-token rows below) when the image succeeds.'},
 {'model': 'GPT Image 2.6 Flare · text input',
  'unitCostCents': 500,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.6-flare text input tokens (the prompt): $5.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-12).'},
 {'model': 'GPT Image 2.6 Flare · image input',
  'unitCostCents': 800,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.6-flare image input tokens (reference images): $8.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-12).'},
 {'model': 'GPT Image 2.6 Flare · image output',
  'unitCostCents': 3000,
  'unit': 'per_million_tokens',
  'notes': 'Official OpenAI Standard rate for gpt-image-2.6-flare image output tokens: $30.00 per 1M tokens '
           '(developers.openai.com/api/docs/pricing, read 2026-11-12). Text output is not billed.'},
 {'model': 'Higgsfield Nano Banana Pro',
  'unitCostCents': 14,
  'unit': 'per_image',
  'notes': 'Nano Banana Pro via Higgsfield MCP (comparison test vs direct Gemini)'},
 {'model': 'Higgsfield Soul',
  'unitCostCents': 10,
  'unit': 'per_image',
  'notes': 'Higgsfield Soul (photoreal); base = 720p, scaled by resolution factor'},
 {'model': 'Higgsfield Seedance 2.0',
  'unitCostCents': 8,
  'unit': 'per_second',
  'notes': 'Seedance 2.0 multi-image via Higgsfield MCP (~3 credits/s)'},
 {'model': 'Higgsfield Seedance 2.0 Mini',
  'unitCostCents': 7,
  'unit': 'per_second',
  'notes': 'Seedance 2.0 Mini via Higgsfield MCP — measured 2.5 credits/s at 720p (1/s at 480p). The '
           "web 'Mini Unlimited' offer does NOT apply to MCP/API jobs."},
 {'model': 'Gemini Omni Flash',
  'unitCostCents': 10,
  'unit': 'per_second',
  'notes': 'gemini-omni-flash-preview (Interactions API); ~$0.10/s 720p output; duration prompt-driven, '
           'billed by requested seconds'},
 {'model': 'Gemini Omni Flash 1.1',
  'unitCostCents': 11,
  'unit': 'per_second',
  'notes': 'gemini-omni-1.1-flash (Interactions API); base = 720p. Published (2026-10): 5,792 video output tokens per '
           'second at $17.50 per 1M = $0.1014/s, rounded up to whole cents; 360p x1/3 (Google blog); input and '
           'thinking tokens not included'},
 {'model': 'Gemini Omni Flash 1.2',
  'unitCostCents': 7,
  'unit': 'per_second',
  'notes': 'gemini-omni-1.2-flash on Vertex AI; published guide price $0.07/s for 720p. Estimate only; 360p x1/3 and input charges need invoice reconciliation.'},
 {'model': 'Magnific Creative',
  'unitCostCents': 20,
  'unit': 'per_image',
  'notes': 'Magnific Upscaler Creative — base rate (~€0.20 / $0.20)'},
 {'model': 'Magnific Precision V2',
  'unitCostCents': 20,
  'unit': 'per_image',
  'notes': 'Magnific Upscaler Precision V2 — base rate (~€0.20 / $0.20)'},
 {'model': 'Magnific Precision V1',
  'unitCostCents': 10,
  'unit': 'per_image',
  'notes': 'Magnific Upscaler Precision V1 — base rate (~€0.10 / $0.10)'},
 {'model': 'Magnific Video Creative',
  'unitCostCents': 900,
  'unit': 'per_1000_frames',
  'notes': 'Veevee estimate per 1000 output frames at 2K (720p/1K x0.78, 4K x1.33). Magnific bills credits per frame by resolution and publishes no rates; calibrate from the dashboard'},
 {'model': 'Magnific Video Creative Turbo',
  'unitCostCents': 900,
  'unit': 'per_1000_frames',
  'notes': 'Veevee estimate per 1000 output frames at 2K (720p/1K x0.78, 4K x1.33). Magnific bills credits per frame by resolution and publishes no rates; calibrate from the dashboard'},
 {'model': 'Magnific Video Precision',
  'unitCostCents': 900,
  'unit': 'per_1000_frames',
  'notes': 'Veevee estimate per 1000 output frames at 2K (720p/1K x0.78, 4K x1.33). Magnific bills credits per frame by resolution and publishes no rates; calibrate from the dashboard'},
 {'model': 'Magnific Video Topaz',
  'unitCostCents': 900,
  'unit': 'per_1000_frames',
  'notes': 'Veevee estimate per 1000 output frames at 2K (720p/1K x0.78, 4K x1.33). Magnific bills credits per frame by resolution and publishes no rates; calibrate from the dashboard'},
 {'model': 'Board AI text',
  'unitCostCents': 250,
  'unit': 'per_million_tokens',
  'notes': 'Veevee estimate for board "Create with AI" text jobs on the agent Gemini model: input characters / 4 plus the whole output budget, all at this rate. Calibrate from the Gemini dashboard'},
 {'model': 'Board AI text (advanced)',
  'unitCostCents': 1000,
  'unit': 'per_million_tokens',
  'notes': 'Veevee estimate for board "Create with AI" text jobs with advanced processing, on the stronger Gemini model (AGENT_LLM_MODEL_ADVANCED): input characters / 4 plus the whole output budget, all at this rate. Calibrate from the Gemini dashboard'},
 {'model': 'Board AI web search',
  'unitCostCents': 1400,
  'unit': 'per_1000_requests',
  'notes': 'Google Search grounding fee for one search run by a Sidekick or Flow step request (sidekick-web, flowstep-web), added to the token cost at the same 1 USD = 100 cents conversion as the Board AI text rows. Gemini API list price: 14 USD per 1,000 search queries for Gemini 3 models (https://ai.google.dev/gemini-api/docs/pricing). The quote and the debit include one fee; an answer that ran no search is charged without it, and further searches are absorbed'}]

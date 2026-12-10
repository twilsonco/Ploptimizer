/**
 * pi-active-memory adapter: JSON-strict fast model.
 *
 * Why this exists (measured on this machine, Dec 2026):
 *   - `PiFastModel` (the built-in `pi-model` adapter) sends a plain chat request.
 *     The local Qwen3.6-35B fast model intermittently returns JSON that
 *     `JSON.parse` rejects (missing commas between properties, unescaped quotes):
 *     ~6% of calls (2 failures / 33 trials on the real 44-minute assistant-capture
 *     prompt). Because `providers.llm.config.candidates` lists a single model, one
 *     bad parse aborts the whole operation -> "No fast model succeeded: ...
 *     Expected ',' or '}' after property value in JSON at position 358".
 *     126 such failures are recorded in the active-memory session logs.
 *   - Forcing server-side JSON mode removes the class entirely: 0/16 failures
 *     with `response_format: {"type":"json_object"}` (0/8 raw HTTP, 0/8 through
 *     pi-ai `completeSimple`), and outputs get ~35% shorter.
 *     `samplingParams` is merged verbatim into the request body by pi-ai's
 *     openai-completions adapter (`Object.assign(params, samplingParams)`), so
 *     JSON mode is reachable without patching node_modules.
 *
 * Install: cp this file to ~/.pi/agent/extensions/active-memory-json-llm.ts
 * Select:  "providers": { "llm": { "adapter": "pi-model-json", ... } }
 */

import { completeSimple, uuidv7 } from "@earendil-works/pi-ai/compat";
import type { ExtensionAPI, ExtensionContext } from "@earendil-works/pi-coding-agent";
import type {
  ActiveMemoryAdapterRegistry,
  FastModelRunner,
  FastModelTokenUsage,
} from "pi-active-memory/src/types.js";
import { parseJsonResponse } from "pi-active-memory/src/utils.js";

const ADAPTER_ID = "pi-model-json";

interface JsonLlmConfig {
  candidates: string[];
  maxTokens: number;
  thinking: "off" | "minimal" | "low" | "medium" | "high";
  /** Extra body keys merged into every request (e.g. a server-specific sampler). */
  samplingParams: Record<string, unknown>;
  /** Attempts per candidate: JSON mode, then JSON mode + temperature 0. */
  attemptsPerCandidate: number;
}

/** Add commas the model dropped and remove trailing ones. Last-resort repair. */
export function repairJson(text: string): string {
  let repaired = text.replace(/,\s*([}\]])/g, "$1");
  // `"value"\n  "key":` -> `"value",\n  "key":`  (the exact failure mode observed)
  repaired = repaired.replace(/"\s*\r?\n(\s*)"/g, (_match, spaces: string) => `",\n${spaces}"`);
  return repaired;
}

/** Coerce the shapes local models emit for the fields the engine reads. */
function normalizeShape(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(normalizeShape);
  if (!value || typeof value !== "object") return value;
  const out: Record<string, unknown> = {};
  for (const [key, raw] of Object.entries(value as Record<string, unknown>)) {
    if ((key === "query" || key === "reason" || key === "text" || key === "evidence" || key === "whyStored") && raw && typeof raw === "object") {
      out[key] = firstString(raw) ?? "";
    } else if (key === "relevantIds" && Array.isArray(raw)) {
      out[key] = raw.map((id) => (typeof id === "object" && id ? firstString(id) ?? String(id) : String(id)));
    } else if (key === "accept" && typeof raw === "string") {
      out[key] = raw.toLowerCase().includes("true");
    } else if (key === "confidence" && typeof raw === "string") {
      const parsed = Number.parseFloat(raw);
      out[key] = Number.isFinite(parsed) ? parsed : raw;
    } else {
      out[key] = normalizeShape(raw);
    }
  }
  return out;
}

function firstString(value: unknown): string | undefined {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) {
    const parts = value.map(firstString).filter((part): part is string => Boolean(part));
    return parts.length ? parts.join(" ") : undefined;
  }
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    for (const key of ["query", "text", "value", "reason", "answer", "content"]) {
      const found = firstString(record[key]);
      if (found) return found;
    }
    for (const entry of Object.values(record)) {
      const found = firstString(entry);
      if (found) return found;
    }
  }
  return undefined;
}

class JsonStrictFastModel implements FastModelRunner {
  private selected?: string;
  private usageHandler?: (usage: FastModelTokenUsage) => void;

  constructor(
    private readonly config: JsonLlmConfig,
    private readonly ctx: ExtensionContext,
  ) {}

  selectedModel(): string | undefined {
    return this.selected;
  }

  onTokenUsage(handler: (usage: FastModelTokenUsage) => void): void {
    this.usageHandler = handler;
  }

  async json<T>(system: string, prompt: string, signal?: AbortSignal): Promise<T> {
    const errors: string[] = [];
    for (const reference of this.config.candidates) {
      const slash = reference.indexOf("/");
      if (slash < 1) {
        errors.push(`${reference}: malformed reference`);
        continue;
      }
      const model = this.ctx.modelRegistry.find(reference.slice(0, slash), reference.slice(slash + 1));
      if (!model) {
        errors.push(`${reference}: model unavailable`);
        continue;
      }
      const auth = await this.ctx.modelRegistry.getApiKeyAndHeaders(model);
      if (!auth.ok || !auth.apiKey) {
        errors.push(`${reference}: ${auth.ok ? "no authentication" : auth.error}`);
        continue;
      }
      for (let attempt = 1; attempt <= this.config.attemptsPerCandidate; attempt += 1) {
        try {
          const response = await completeSimple(
            model,
            {
              systemPrompt: system,
              messages: [{ role: "user", content: [{ type: "text", text: prompt }], timestamp: Date.now() }],
            },
            {
              apiKey: auth.apiKey,
              headers: auth.headers,
              env: auth.env,
              reasoning: this.config.thinking === "off" ? undefined : this.config.thinking,
              maxTokens: this.config.maxTokens,
              cacheRetention: "none",
              signal,
              sessionId: uuidv7(),
              // Object.assign'd into the request body by pi-ai's openai-completions adapter.
              samplingParams: {
                ...this.config.samplingParams,
                response_format: { type: "json_object" },
                ...(attempt > 1 ? { temperature: 0 } : {}),
              },
            },
          );
          if (response.usage) this.usageHandler?.({ input: response.usage.input, output: response.usage.output });
          if (response.stopReason === "error" || response.stopReason === "aborted") {
            throw new Error(response.errorMessage || `Model stopped with ${response.stopReason}`);
          }
          const text = response.content
            .filter((part): part is { type: "text"; text: string } => part.type === "text")
            .map((part) => part.text)
            .join("\n");
          const parsed = parseJsonWithRepair<T>(text);
          this.selected = reference;
          return parsed;
        } catch (error) {
          if (signal?.aborted) throw error;
          errors.push(`${reference} (attempt ${attempt}): ${error instanceof Error ? error.message : String(error)}`);
        }
      }
    }
    throw new Error(`No fast model succeeded: ${errors.join("; ")}`);
  }
}

function parseJsonWithRepair<T>(text: string): T {
  try {
    return normalizeShape(parseJsonResponse(text)) as T;
  } catch (firstError) {
    const message = firstError instanceof Error ? firstError.message : String(firstError);
    // A truncated reply is not repairable by comma surgery; report it distinctly.
    if (/Unterminated|Unexpected end|did not return JSON|malformed JSON/i.test(message)) throw firstError;
    return normalizeShape(parseJsonResponse(repairJson(text))) as T;
  }
}

export default function extension(pi: ExtensionAPI): void {
  pi.events.on("pi-active-memory:register-adapters", (value) => {
    const adapters = value as ActiveMemoryAdapterRegistry;
    adapters.registerLlm(ADAPTER_ID, (config, context) => {
      const candidates = Array.isArray(config.candidates)
        ? config.candidates.filter((item): item is string => typeof item === "string" && item.trim().length > 0)
        : [];
      if (!candidates.length) throw new Error("providers.llm.config.candidates must be a non-empty string array");
      const maxTokens = typeof config.maxTokens === "number" && Number.isFinite(config.maxTokens) ? config.maxTokens : 2000;
      const thinking = config.thinking;
      const samplingParams =
        config.samplingParams && typeof config.samplingParams === "object" && !Array.isArray(config.samplingParams)
          ? (config.samplingParams as Record<string, unknown>)
          : {};
      return new JsonStrictFastModel(
        {
          candidates,
          maxTokens,
          thinking: thinking === "minimal" || thinking === "low" || thinking === "medium" || thinking === "high" ? thinking : "off",
          samplingParams,
          attemptsPerCandidate:
            typeof config.attemptsPerCandidate === "number" && config.attemptsPerCandidate >= 1
              ? Math.min(Math.floor(config.attemptsPerCandidate), 4)
              : 2,
        } satisfies JsonLlmConfig,
        context.extensionContext,
      );
    });
  });
}

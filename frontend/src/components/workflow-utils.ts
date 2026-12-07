import type { CanvasNode } from "../types";

export type WorkflowPort = {
  key?: string;
  name: string;
  kind: "image" | "video" | "audio" | "text" | "number" | "select" | "media";
  role?: string;
  nodeId: string;
  defaultValue?: unknown;
  optional?: boolean;
  bypassed?: boolean;
  missingFile?: boolean;
  advanced?: boolean;
  unit?: string;
  options?: unknown[];
};

export type WorkflowOutput = {
  name: string;
  nodeId: string;
  classType?: string;
  kind?: string;
  isSaveNode?: boolean;
  defaultEnabled?: boolean;
};

export type WorkflowSummary = {
  id: string;
  name: string;
  source?: string;
  ports: WorkflowPort[];
  outputs: WorkflowOutput[];
  warnings?: string[];
  updatedAt: number;
};

export type WorkflowNodeContent = {
  workflowId?: string;
  bindings?: Record<string, string>;
  values?: Record<string, string | number>;
  enabledOutputs?: string[];
  lastPromptId?: string | null;
};

export function portKeyOf(port: WorkflowPort): string {
  return port.key ?? port.name;
}

export function parseWorkflowContent(raw: string): WorkflowNodeContent {
  try {
    const obj = JSON.parse(raw || "{}");
    return obj && typeof obj === "object" ? (obj as WorkflowNodeContent) : {};
  } catch {
    return {};
  }
}

export function matchesPortKind(node: CanvasNode, kind: WorkflowPort["kind"]): boolean {
  if (kind === "image") return node.type === "image" || node.type === "image-mask";
  if (kind === "video") return node.type === "video";
  if (kind === "audio") return node.type === "audio" || node.type === "video";
  if (kind === "media") return node.type === "video" || node.type === "audio" || node.type === "image";
  if (kind === "select") return false;
  return node.type === "text" || node.type === "sticky-note";
}

function portAutoPriority(port: WorkflowPort, inp: CanvasNode): number {
  const role = port.role ?? port.kind;
  if (inp.type === "text" || inp.type === "sticky-note") {
    if (role === "system_prompt") return 999; // Never auto-claim system prompt
    if (role === "prompt") return 1;
    if (role === "lyrics") return 2;
    if (role === "negative_prompt") return 3;
    return 10;
  }
  if (inp.type === "image" || inp.type === "image-mask") {
    if (inp.type === "image-mask" && role === "mask") return 1;
    if (role === "first_frame") return 2;
    if (role === "last_frame") return 3;
    if (role === "reference_image") return 4;
    return 10;
  }
  if (inp.type === "video") {
    if (port.kind === "video") return 1;
    if (port.kind === "media") return 2;
    if (port.kind === "audio") return 5;
    return 10;
  }
  if (inp.type === "audio" && port.kind === "audio") return 1;
  return 10;
}

/** Auto-bind newly connected upstream nodes to matching empty ports by semantic role. */
export function computeAutoBindings(
  wf: WorkflowSummary,
  inputs: CanvasNode[],
  currentBindings: Record<string, string>,
): { bindings: Record<string, string>; changed: boolean } {
  const bindings = { ...currentBindings };
  const inputIds = new Set(inputs.map((n) => n.id));
  let changed = false;

  for (const [k, srcId] of Object.entries(bindings)) {
    if (srcId && !inputIds.has(srcId)) {
      delete bindings[k];
      changed = true;
    }
  }

  const alreadyBound = new Set(Object.values(bindings));
  for (const inp of inputs) {
    if (alreadyBound.has(inp.id)) continue;
    const candidates = wf.ports
      .filter((p) => {
        const pk = portKeyOf(p);
        if (bindings[pk] || bindings[p.name]) return false;
        if (!matchesPortKind(inp, p.kind)) return false;
        if ((inp.type === "text" || inp.type === "sticky-note") && p.role === "system_prompt") {
          return false;
        }
        return true;
      })
      .sort((a, b) => portAutoPriority(a, inp) - portAutoPriority(b, inp));

    const target = candidates[0];
    if (target) {
      bindings[portKeyOf(target)] = inp.id;
      alreadyBound.add(inp.id);
      changed = true;
    }
  }
  return { bindings, changed };
}

export function formatPortDefault(port: WorkflowPort): string {
  if (port.defaultValue === undefined || port.defaultValue === null) return "";
  return String(port.defaultValue);
}

export function computeResolutionPreview(
  aspectRatio: string,
  megapixels: number,
  multiple = 32,
): { width: number; height: number } | null {
  const m = /(\d+(?:\.\d+)?)\s*[:/]\s*(\d+(?:\.\d+)?)/.exec(aspectRatio);
  if (!m) return null;
  const rw = Number(m[1]);
  const rh = Number(m[2]);
  if (!(rw > 0) || !(rh > 0) || !(megapixels > 0)) return null;
  const totalPx = megapixels * 1_000_000;
  const ratio = rw / rh;
  const rawW = Math.sqrt(totalPx * ratio);
  const rawH = Math.sqrt(totalPx / ratio);
  const w = Math.max(multiple, Math.round(rawW / multiple) * multiple);
  const h = Math.max(multiple, Math.round(rawH / multiple) * multiple);
  return { width: w, height: h };
}
